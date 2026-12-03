"""Event ingestion: dedup, the contact allowlist, and encrypted storage.

ingest() is the single enforcement point for the contact allowlist — every
channel (native connectors, MCP-derived senders, chat surfaces) funnels
here, so a non-allowlisted sender's content is dropped before it ever
touches storage. The only trace is an audit entry saying a drop happened;
the content itself is never written anywhere.

Dedup is structural: a keyed HMAC over the canonical payload, with
UNIQUE(source_token, dedup_mac) in the database — the same thing arriving
twice is stored once, without a lock or a race, and the tag leaks nothing
about the content.

When a sender is provided it is merged into the encrypted payload under
"_sender" (so the salience judge and the context builder can see who it
came from, and the DB never stores the handle in plaintext).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg

from ..authz.audit import AuditLog
from ..config import ContactsConfig
from ..vault.scope import KeyScope
from .commitments import Commitments
from .crypto import Cipher
from .enrich import Enricher, ExtractedFact, enrichment_text, heuristic_floor
from .entities import Entities, Sender, normalize_handle
from .event_rows import CipherEventRows, EventRows, ScopedEventRows
from .facts import Facts
from .indexes import IndexedEvent, MemoryIndex, decode_event_row, decode_extra
from .mail import MAIL_KIND, parse_addresses

if TYPE_CHECKING:
    from .vectors import VectorMemory

log = logging.getLogger("aether.memory.events")

SENDER_KEY = "_sender"


def canonical_payload(kind: str, payload: dict[str, Any]) -> bytes:
    """The canonical bytes dedup is computed over — one helper so the
    legacy SHA-256 and the sealed keyed tag can never disagree."""
    blob = json.dumps(
        {"kind": kind, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return blob.encode("utf-8")


def content_hash(kind: str, payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_payload(kind, payload)).hexdigest()


def _bare(handle: str) -> str:
    h = (handle or "").strip().lower()
    if h.startswith("mailto:"):
        h = h[7:]
    return h.lstrip("@")


def is_allowlisted(contacts: ContactsConfig, app: str, sender: Sender | None) -> bool:
    """The user decides which contacts the agent may see, per app.

    Each app's effective mode is its own switch when it sets one, else the
    section default. "off" sees everything. A senderless event (scheduler
    ticks, screen captures, internal observations) can't be filtered. A
    sender matches a rule from the app's own list or the cross-app bucket
    when their normalized handles agree, or — for platform-agnostic ("*")
    rules — when the bare handle agrees across platforms.
    """
    section = getattr(contacts, app, None)  # AppContacts for every known app key
    mode = section.mode if section is not None and section.mode is not None else contacts.mode
    if mode != "enforce" or sender is None:
        return True
    # the panel's own surfaces are token-guarded — whoever reached them is
    # the owner with the credential in hand, so "web" has no third-party
    # sender for the list to gate (the screen-capture precedent: the
    # owner's own content is never filtered)
    if sender.platform == "web":
        return True
    rules = list(contacts.allowlist)
    if section is not None:
        rules += section.allowlist
    handles = (sender.handle, *sender.aliases)
    normalized = {normalize_handle(sender.platform, handle) for handle in handles}
    bare = {_bare(handle) for handle in handles} - {""}
    for rule in rules:
        if normalize_handle(rule.platform, rule.handle) in normalized:
            return True
        if rule.platform == "*" and _bare(rule.handle) in bare:
            return True
    return False


@dataclass
class Event:
    id: int
    source: str
    kind: str
    occurred_at: datetime
    payload: dict[str, Any]
    salience_score: float
    memorable: bool
    meta: dict[str, Any]
    # write-time enrichment: decoded out of the sealed meta so a
    # reader never has to know which dict key holds which label
    urgency: int = 0
    needs_reply: bool = False
    noise: bool = False
    deadline_at: datetime | None = None
    summary: str = ""
    entity_ids: tuple[int, ...] = ()


@dataclass
class IngestResult:
    stored: bool
    reason: str  # "new" | "duplicate" | "filtered:contacts"
    event_id: int | None = None


def event_text(event: Event) -> str:
    """The stable string the salience judge and search score against."""
    return json.dumps(event.payload, sort_keys=True, ensure_ascii=False, default=str)


class EventStore:
    def __init__(
        self,
        pool: asyncpg.Pool,
        cipher: Cipher | None,
        audit: AuditLog,
        contacts: ContactsConfig,
        indexer: VectorMemory | None = None,
        index: MemoryIndex | None = None,
        cold_batch: int = 500,
        entities: Entities | None = None,
        commitments: Commitments | None = None,
        enricher: Enricher | None = None,
        facts: Facts | None = None,
        enrichment: bool = False,
        *,
        rows: EventRows | None = None,
    ) -> None:
        if cipher is not None and rows is not None:
            raise ValueError("EventStore takes either cipher or rows, not both")
        self._rows: EventRows = rows if rows is not None else CipherEventRows(cipher)
        self._scoped = self._rows.scoped
        if self._scoped:
            # A scoped task reads and writes straight against the database.
            # The app-wide plaintext index and detached enrichment belong to
            # the legacy serving path: sharing them would leak scoped
            # plaintext into a cache that outlives the task, or run legacy
            # stores under a scope that never authorized them.
            if index is not None or indexer is not None:
                raise ValueError("a scoped event store must not be given the shared index")
            if entities or commitments or enricher or facts or enrichment:
                raise ValueError("a scoped event store does not run detached enrichment")
        self._pool = pool
        self._audit = audit
        self._contacts = contacts
        self._indexer = indexer
        self._index = index
        self._cold_batch = cold_batch
        self._entities = entities
        self._commitments = commitments
        self._enricher = enricher
        self._facts = facts
        self._enrichment = enrichment
        # the alert engine joins here after it exists, because matching on
        # ingest is where a notification candidate is born
        self._proactive: Any = None
        # background enrichment in flight, by event id — tracked so a turn
        # can wait for the events it is about to read without waiting for
        # every other event, and shutdown/tests can wait for all of them
        self._enriching: dict[int, asyncio.Task[None]] = {}
        # One lock for every sealed-meta merge. Salience and enrichment are
        # both read-modify-write on the same blob, and two spawned writers
        # racing would silently drop whichever finished first. Writes are a
        # couple per event, so one lock costs nothing worth measuring.
        self._meta_lock = asyncio.Lock()

    @classmethod
    def scoped(
        cls,
        pool: asyncpg.Pool,
        scope: KeyScope,
        audit: AuditLog,
        contacts: ContactsConfig,
        *,
        cat: str = "memory",
        ver: int = 1,
        cold_batch: int = 500,
        index: MemoryIndex | None = None,
        indexer: VectorMemory | None = None,
    ) -> EventStore:
        """Explicit scoped construction. The caller owns the task and its
        scope and passes it in; giving a scoped store the shared index is a
        configuration error, not a silent fallback."""
        return cls(
            pool,
            None,
            audit,
            contacts,
            indexer=indexer,
            index=index,
            cold_batch=cold_batch,
            rows=ScopedEventRows(scope, cat=cat, ver=ver),
        )

    async def wait_idle(self) -> None:
        """Every enrichment currently in flight.

        Cancelling this wait never cancels the work: the tasks are
        independent and keep running, so a caller that stops waiting loses
        only the wait, not the enrichment. Alert matching rides the same
        task, so waiting here also waits out the candidate an event earns.
        """
        while self._enriching:
            tasks = list(self._enriching.values())
            done, _ = await asyncio.wait(tasks)
            for task in done:
                if not task.cancelled():
                    task.exception()  # retrieve it; never raise from a wait

    async def wait_for_events(
        self, event_ids: Iterable[int], timeout: float | None = None
    ) -> set[int]:
        """Wait for these events' enrichment, up to ``timeout`` seconds.

        Returns the ids still enriching when the deadline expires. The
        tasks keep running either way — this only bounds the caller's wait.
        An event with no task (already enriched, or never spawned) is not
        pending.
        """
        wanted = {int(event_id) for event_id in event_ids}
        tasks = {
            event_id: self._enriching[event_id]
            for event_id in wanted
            if event_id in self._enriching
        }
        if not tasks:
            return set()
        done, pending = await asyncio.wait(tasks.values(), timeout=timeout)
        for task in done:
            if not task.cancelled():
                task.exception()  # retrieve it; never raise from a wait
        return {event_id for event_id, task in tasks.items() if task in pending}

    def attach_proactive(self, proactive: Any) -> None:
        """Join the alert engine to the store.

        The store is the one place every channel funnels an event through,
        so the evaluator lives on the same task that already links
        addresses and classifies: a match never delays ingest, and
        ``wait_idle`` covers it."""
        if self._scoped:
            raise ValueError("a scoped event store does not run detached enrichment")
        self._proactive = proactive

    def attach_enrichment(
        self,
        *,
        entities: Entities | None = None,
        commitments: Commitments | None = None,
        enricher: Enricher | None = None,
        facts: Facts | None = None,
        enrichment: bool = False,
    ) -> None:
        """Join the write-time enrichment pieces to the store.

        The store is built before the identity layer, which needs the model
        registry, which needs the connectors — so the two are wired
        together here rather than by reordering boot. Until this is called,
        ingest stores exactly what it stored before: the floor still runs
        (it needs nothing), but nothing is linked and nothing is classified.
        """
        if self._scoped:
            raise ValueError("a scoped event store does not run detached enrichment")
        self._entities = entities
        self._commitments = commitments
        self._enricher = enricher
        self._facts = facts
        self._enrichment = enrichment

    # -- ingestion ----------------------------------------------------------

    async def ingest(
        self,
        *,
        source: str,
        kind: str,
        payload: dict[str, Any],
        sender: Sender | None = None,
        occurred_at: datetime | None = None,
        meta: dict[str, Any] | None = None,
        dedup_key: str | None = None,
    ) -> IngestResult:
        self._rows.preflight()
        if sender is not None and not is_allowlisted(self._contacts, sender.platform, sender):
            await self._audit.append(
                actor="system",
                tool_name=f"ingest:{source}",
                decision="filtered",
                params={
                    "sender_platform": sender.platform,
                    "sender_handle": sender.handle,
                },
                outcome="filtered by contact allowlist",
            )
            return IngestResult(stored=False, reason="filtered:contacts")

        stored_payload = dict(payload)
        if sender is not None:
            stored_payload[SENDER_KEY] = {
                "platform": sender.platform,
                "handle": sender.handle,
            }
        when = occurred_at or datetime.now(tz=UTC)
        extra = dict(meta or {})
        # The deterministic floor runs here, synchronously, before anything
        # is written: whatever else is late — the classifier, the
        # embedder, the network — an event whose own words say "urgent" is
        # never invisible. It is not behind the enrichment flag because the
        # one thing that must not fail is the one thing that cannot fail.
        floor = heuristic_floor(enrichment_text(kind, stored_payload))
        if floor:
            extra["urgency"] = max(int(extra.get("urgency") or 0), floor)
            extra["urgency_floor"] = True
        sealed_meta = {
            "source": source,
            "kind": kind,
            "occurred_at": when.isoformat(),
            "salience": 0.0,
            "memorable": False,
            "extra": extra,
        }
        if dedup_key is not None:
            # the source's own identity for this thing (a provider message
            # id), tagged on its own instead of over the payload — a refetch
            # that changed the body is still the same message. Keep the exact
            # input inside sealed metadata so a later key change can retag it.
            sealed_meta["dedup_key"] = dedup_key
            dedup_input = b"dedup:" + dedup_key.encode("utf-8")
        else:
            dedup_input = canonical_payload(kind, stored_payload)
        dedup_tag = self._rows.dedup_tag(dedup_input)
        forgotten_tags = (dedup_tag, *self._rows.historical_dedup_tags(dedup_input))

        async with self._pool.acquire() as conn, conn.transaction():
            retained = await self._rows.verify_historical_dedup(conn, dedup_input)
            # a forgotten item stays forgotten: the poller re-fetches the same
            # message, and the tombstone is the only thing that can refuse it
            if await conn.fetchval(
                "SELECT 1 FROM forgotten_events WHERE dedup_mac = ANY($1::bytea[])",
                [*forgotten_tags, *retained],
            ):
                return IngestResult(stored=False, reason="forgotten")
            row = await conn.fetchrow(
                "INSERT INTO events (payload_enc, meta_enc, key_version,"
                " source_token, dedup_mac)"
                " VALUES ($1, $2, $3, $4, $5)"
                " ON CONFLICT (source_token, dedup_mac)"
                " WHERE source_token IS NOT NULL AND dedup_mac IS NOT NULL"
                " DO NOTHING"
                " RETURNING id",
                b"",  # placeholder until the id exists; replaced below, same transaction
                b"",
                self._rows.key_version,
                self._rows.source_token(source),
                dedup_tag,
            )
            if row is None:
                return IngestResult(stored=False, reason="duplicate")
            event_id = row["id"]
            blob = self._rows.seal(stored_payload, column="payload_enc", row_id=event_id)
            sealed_meta_blob = self._rows.seal(sealed_meta, column="meta_enc", row_id=event_id)
            await conn.execute(
                "UPDATE events SET payload_enc = $1, meta_enc = $2 WHERE id = $3",
                blob,
                sealed_meta_blob,
                event_id,
            )
        if self._index is not None:
            self._index.upsert(
                IndexedEvent(
                    id=event_id,
                    source=source,
                    kind=kind,
                    occurred_at=when,
                    salience_score=0.0,
                    memorable=False,
                    payload=stored_payload,
                    meta=extra,
                    **decode_extra(extra),
                )
            )
        # the single indexing choke point: outside the transaction (the FK
        # row is committed), duplicates never reach it — one event, one
        # indexing. shared_doc is skipped by the vector layer itself (the
        # attachment processor indexes the full document text). The call
        # returns at once — the embed+insert runs on a background task, so
        # ingest never waits on the embedding API; a failure leaves
        # indexed_at unset for the loop's backfill to retry.
        if self._indexer is not None:
            try:
                await self._indexer.index_event(
                    event_id,
                    source,
                    kind,
                    stored_payload,
                    when,
                )
            except Exception:
                log.warning(
                    "indexing failed for event %s — backfill will retry", event_id, exc_info=True
                )
        if not self._scoped and (
            self._entities is not None
            or (self._enricher is not None and self._enrichment)
            or self._proactive is not None
        ):
            self._spawn_enrichment(event_id, kind, stored_payload, when)
        return IngestResult(stored=True, reason="new", event_id=event_id)

    # -- write-time enrichment -----------------------------------------------

    def _spawn_enrichment(
        self, event_id: int, kind: str, payload: dict[str, Any], occurred_at: datetime
    ) -> None:
        """Start the slow half of enrichment without making ingest wait.

        Linking addresses needs the database and classifying needs a model
        turn; neither belongs in front of a reply. The event is already
        stored and already floor-scored, so this task only adds to what is
        known — a failure costs detail, never the event.
        """
        task = asyncio.create_task(self._enrich(event_id, kind, payload, occurred_at))
        self._enriching[event_id] = task
        task.add_done_callback(
            lambda done, event_id=event_id: self._reap_enrichment(event_id, done)
        )

    def _reap_enrichment(self, event_id: int, task: asyncio.Task[None]) -> None:
        """Drop a finished task, but never let a newer task for the same
        event be forgotten if one somehow replaced it."""
        if self._enriching.get(event_id) is task:
            del self._enriching[event_id]
        if not task.cancelled():
            task.exception()  # retrieve it; a failure already logged itself

    async def _enrich(
        self, event_id: int, kind: str, payload: dict[str, Any], occurred_at: datetime
    ) -> None:
        extra: dict[str, Any] = {}
        trusted = True
        if self._entities is not None:
            try:
                extra.update(await self._link_addresses(event_id, kind, payload))
            except Exception:
                log.warning("entity linking failed for event %s", event_id, exc_info=True)
        if self._entities is not None and kind == MAIL_KIND:
            # a mail from someone other than the owner is untrusted content:
            # it can inform recall, but it cannot establish a reserved fact
            try:
                trusted = await self._mail_is_trusted(payload)
            except Exception:
                trusted = False
        if self._enricher is not None and self._enrichment:
            try:
                result = await self._enricher.enrich(
                    enrichment_text(kind, payload), occurred_at=occurred_at
                )
            except Exception:
                log.warning("enrichment failed for event %s", event_id, exc_info=True)
                result = None
            if result is not None:
                extra.update(result.to_extra())
                if self._commitments is not None and result.commitments:
                    await self._commitments.add_many(
                        [
                            {
                                "kind": commitment.kind,
                                "text": commitment.text,
                                "due_at": commitment.due_at,
                            }
                            for commitment in result.commitments
                        ],
                        source_event_id=event_id,
                        counterparty_identity_id=_first(extra.get("entities")),
                        urgency=result.urgency,
                        thread_id=str(payload.get("thread_id") or ""),
                        document=_document_name(payload),
                        media_id=_int_or_none(payload.get("media_id")),
                    )
                if self._facts is not None and result.facts:
                    await self._consolidate_facts(result.facts, event_id, trusted)
                if result.noise and self._indexer is not None:
                    # a noise event keeps its one-line summary instead of a
                    # chunk per paragraph, so it stops winning retrieval
                    try:
                        await self._indexer.replace_with_summary(
                            event_id, result.summary or str(payload.get("subject") or "")
                        )
                    except Exception:
                        log.warning("could not collapse noise event %s", event_id, exc_info=True)
        if extra:
            await self.merge_meta(event_id, extra)
        if self._proactive is not None:
            # matching rides this same tracked task, so it never sits in
            # front of a reply and `wait_idle` can wait it out. A match
            # queues a sealed notification candidate; delivery is the
            # engine's own pass, not a model turn.
            try:
                event = await self.get(event_id)
                if event is not None:
                    labels = await self._proactive.evaluate_event(event)
                    if labels:
                        await self.merge_meta(event_id, {"alert_matches": labels})
            except Exception:
                log.warning("proactive evaluation failed for event %s", event_id, exc_info=True)

    async def _link_addresses(
        self, event_id: int, kind: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Link every address an event carries to an identity.

        Fill the event's own envelope from what the mail carried, and never
        from a guess: an unknown display name that looks like the owner's
        produces a question, not a merge.
        """
        if kind != MAIL_KIND:
            return {}
        assert self._entities is not None
        seen: list[int] = []
        for field in ("sender", "to", "cc"):
            for address in parse_addresses(payload.get(field)):
                linked = await self._entities.link_address("email", address.address, address.name)
                if linked is None:
                    continue
                if linked.entity.id not in seen:
                    seen.append(linked.entity.id)
                if linked.alias_candidate and linked.alias_owner_id is not None:
                    # ask once, and only on a later human turn
                    await self._entities.ask_alias_once(
                        linked.entity.id,
                        address=address.address,
                        name=address.name,
                        owner_name=str(linked.alias_owner_id),
                    )
        if not seen:
            return {}
        return {"entities": seen}

    async def _mail_is_trusted(self, payload: dict[str, Any]) -> bool:
        """True when the mail came from one of the owner's own addresses.

        A mail from anyone else is untrusted content: it may be recalled,
        but it cannot establish a reserved fact (identity, contacts,
        policy, alerts) on its own.
        """
        assert self._entities is not None
        addresses = parse_addresses(payload.get("sender"))
        if not addresses:
            return True
        for address in addresses:
            if await self._entities.is_owner_address("email", address.address):
                return True
        return False

    async def _consolidate_facts(
        self, candidates: list[ExtractedFact], event_id: int, trusted: bool
    ) -> None:
        """Fold the classifier's candidate claims into the facts layer.

        One bad candidate never costs the others, and the event id is the
        mandatory provenance. The subject resolves to the owner's identity
        when the claim is about the user, and otherwise stays a label in the
        fact's own sealed body.
        """
        assert self._facts is not None
        for candidate in candidates:
            try:
                subject_id = await self._fact_subject_identity(candidate.subject)
                await self._facts.consolidate(
                    subject_identity_id=subject_id,
                    subject=candidate.subject,
                    key=candidate.key,
                    value=candidate.value,
                    type=candidate.type,
                    provenance=[event_id],
                    trusted=trusted,
                )
            except Exception:
                log.warning("could not consolidate a fact from event %s", event_id)

    async def _fact_subject_identity(self, subject: str) -> int | None:
        """The owner's identity when the claim is about the user, else None."""
        if self._entities is None:
            return None
        label = " ".join((subject or "").split()).lower()
        if label not in {"user", "me", "i", "owner", "myself"}:
            return None
        try:
            owner = await self._entities.owner_entity()
        except Exception:
            return None
        return owner.id if owner is not None else None

    async def merge_meta(
        self,
        event_id: int,
        extra: dict[str, Any],
        *,
        salience: float | None = None,
        memorable: bool | None = None,
    ) -> None:
        """Merge against the current database row across task instances."""
        self._rows.preflight()
        async with self._meta_lock:
            async with self._pool.acquire() as conn, conn.transaction():
                row = await conn.fetchrow(
                    "SELECT meta_enc FROM events WHERE id = $1 FOR UPDATE",
                    event_id,
                )
                if row is None:
                    return
                sealed_meta = self._rows.open(row["meta_enc"], column="meta_enc", row_id=event_id)
                merged = {**(sealed_meta.get("extra") or {}), **extra}
                score = float(sealed_meta.get("salience", 0.0) if salience is None else salience)
                keep = bool(sealed_meta.get("memorable", False) if memorable is None else memorable)
                sealed_meta.update(extra=merged, salience=score, memorable=keep)
                await conn.execute(
                    "UPDATE events SET meta_enc = $1, key_version = $2 WHERE id = $3",
                    self._rows.seal(sealed_meta, column="meta_enc", row_id=event_id),
                    self._rows.key_version,
                    event_id,
                )
            if self._index is not None:
                self._index.update_salience(event_id, score, keep, merged)

    # -- reads ----------------------------------------------------------------

    async def get(self, event_id: int) -> Event | None:
        self._rows.preflight()
        if self._index is not None:
            indexed = self._index.get(event_id)
            if indexed is not None:
                return self._from_index(indexed)
        row = await self._pool.fetchrow(
            "SELECT id, payload_enc, meta_enc, created_at FROM events WHERE id = $1",
            event_id,
        )
        if row is None:
            return None
        return self._to_event(row)

    async def recent_memorable(self, limit: int = 50, hours: float | None = None) -> list[Event]:
        self._rows.preflight()
        if self._index is not None:
            since = datetime.now(UTC) - timedelta(hours=hours) if hours is not None else None
            if since is not None:
                await self._index.ensure_since(
                    self._pool, self._rows, since, batch=self._cold_batch
                )
            events = self._index.recent_memorable(limit * 4)
            if since is not None:
                events = [event for event in events if event.occurred_at >= since]
            return [self._from_index(event) for event in events[:limit]]
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events ORDER BY id DESC LIMIT $1",
            limit * 8,
        )
        since = datetime.now(UTC) - timedelta(hours=hours) if hours is not None else None
        events = [self._to_event(row) for row in rows]
        events = [event for event in events if event.memorable]
        if since is not None:
            events = [event for event in events if event.occurred_at >= since]
        events.sort(key=lambda event: event.occurred_at, reverse=True)
        return events[:limit]

    async def count_recent(self, source: str, hours: float = 1.0) -> int:
        self._rows.preflight()
        if self._index is not None:
            since = datetime.now(UTC) - timedelta(hours=hours)
            await self._index.ensure_since(self._pool, self._rows, since, batch=self._cold_batch)
            return self._index.count_since(source, since)
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events ORDER BY id DESC LIMIT 5000"
        )
        since = datetime.now(UTC) - timedelta(hours=hours)
        count = 0
        for row in rows:
            event = self._to_event(row)
            if event.source == source and event.occurred_at >= since:
                count += 1
        return count

    async def list_since(self, after_id: int, limit: int = 50) -> list[Event]:
        """Events ingested after an id, oldest first — the agent loop's
        observation stream; `after_id` starts at max_id() on boot so the
        agent never replays its whole history."""
        self._rows.preflight()
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events"
            " WHERE id > $1 ORDER BY id LIMIT $2",
            after_id,
            limit,
        )
        return [self._to_event(r) for r in rows]

    async def max_id(self) -> int:
        self._rows.preflight()
        if self._index is not None and self._index.max_id:
            return self._index.max_id
        return await self._pool.fetchval("SELECT COALESCE(MAX(id), 0) FROM events")

    async def recent(self, limit: int = 50, offset: int = 0) -> list[Event]:
        """Newest events, memorable or not — the web feed's source."""
        self._rows.preflight()
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events ORDER BY id DESC"
            " LIMIT $1 OFFSET $2",
            limit,
            max(0, offset),
        )
        return [self._to_event(r) for r in rows]

    async def count_memorable_since(self, since: datetime) -> int:
        self._rows.preflight()
        if self._index is not None:
            await self._index.ensure_since(self._pool, self._rows, since, batch=self._cold_batch)
            return self._index.count_memorable_since(since)
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events ORDER BY id DESC LIMIT 5000"
        )
        count = 0
        for row in rows:
            event = self._to_event(row)
            if event.memorable and event.occurred_at >= since:
                count += 1
        return count

    # -- updates ---------------------------------------------------------------

    async def update_salience(
        self,
        event_id: int,
        score: float,
        memorable: bool,
        category: str = "",
        actionability: str = "",
    ) -> None:
        extra = {
            k: v for k, v in {"category": category, "actionability": actionability}.items() if v
        }
        await self.merge_meta(event_id, extra, salience=score, memorable=memorable)

    # -- internals ----------------------------------------------------------------

    @staticmethod
    def _from_index(event: IndexedEvent) -> Event:
        return Event(
            id=event.id,
            source=event.source,
            kind=event.kind,
            occurred_at=event.occurred_at,
            payload=event.payload,
            salience_score=event.salience_score,
            memorable=event.memorable,
            meta=event.meta,
            urgency=event.urgency,
            needs_reply=event.needs_reply,
            noise=event.noise,
            deadline_at=event.deadline_at,
            summary=event.summary,
            entity_ids=event.entity_ids,
        )

    def _to_event(self, row: asyncpg.Record) -> Event:
        if self._scoped:
            # A scoped read fails closed: a missing grant, a corrupt or a
            # wrong-version AE2 row raises rather than degrading to an empty
            # event that would hide the problem.
            return self._from_index(decode_event_row(self._rows, row))
        try:
            return self._from_index(decode_event_row(self._rows, row))
        except Exception:
            log.warning("event %s undecryptable — payload replaced with {}", row["id"])
            return Event(
                id=row["id"],
                source="",
                kind="",
                occurred_at=row.get("created_at") or datetime.now(UTC),
                payload={},
                salience_score=0.0,
                memorable=False,
                meta={},
            )


def start_of_today(now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _first(values: Any) -> int | None:
    """The first identity an event was linked to — the counterparty a
    commitment belongs to, when the event names one."""
    if isinstance(values, (list, tuple)) and values:
        first = values[0]
        return int(first) if isinstance(first, int) else None
    return None


def _document_name(payload: dict[str, Any]) -> str:
    """The document a commitment can be linked to, when the event names one."""
    for key in ("filename", "document", "doc"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None
