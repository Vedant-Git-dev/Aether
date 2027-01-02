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
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg

from ..authz.audit import AuditLog
from ..config import ContactsConfig
from ..scope import (
    current_scope,
    in_model_context,
    require_access,
    scope_key,
    visible_event,
    visible_upload,
)
from ..whatsapp_identity import contact, phone
from .access import at_revision, revision
from .commitments import OPEN, Commitment, Commitments
from .crypto import Cipher
from .enrich import (
    Enricher,
    Enrichment,
    ExtractedCommitment,
    ExtractedFact,
    enrichment_text,
    heuristic_floor,
    is_reminder_request,
)
from .entities import Entities, Sender, normalize_handle
from .facts import OWNER_LABELS, Facts
from .indexes import IndexedEvent, MemoryIndex, decode_event_row, decode_extra
from .mail import MAIL_KIND, MAIL_SOURCE, parse_addresses, sent_body
from .storage import guard_write
from .uploads import UPLOAD_KINDS, upload_token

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


def _promise_span(words: str, evidence: str) -> str:
    """Return original, whole words outside quoted speech, allowing case changes."""
    if not evidence or not words:
        return ""
    needle = evidence.casefold()

    def match(passage: str) -> str:
        folded = passage.casefold()
        # Case folding can expand characters; never use shifted offsets.
        if len(folded) != len(passage) or len(needle) != len(evidence):
            folded, target = passage, evidence
        else:
            target = needle
        start = folded.find(target)
        while start != -1:
            end = start + len(target)
            if (
                not (start and passage[start - 1].isalnum())
                and not passage[end : end + 1].isalnum()
            ):
                return passage[start:end]
            start = folded.find(target, start + 1)
        return ""

    # Keep word-internal apostrophes. Don't join separate passages or
    # count text after an unmatched opening quote.
    start = depth = 0
    for i, char in enumerate(words):
        category = unicodedata.category(char)
        if category not in ("Pi", "Pf") and char not in "\"'":
            continue
        if i and words[i - 1].isalnum() and words[i + 1 : i + 2].isalnum():
            continue
        if not depth and (span := match(words[start:i])):
            return span
        if category == "Pi" or (category != "Pf" and not depth):
            depth += 1
        elif depth:
            depth -= 1
        start = i + 1
    return "" if depth else match(words[start:])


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
    if app == "whatsapp" and (not sender or sender.platform != app or not sender.handle.strip()):
        return False
    if mode != "enforce" or sender is None:
        return True
    # the panel's own surfaces are token-guarded — whoever reached them is
    # the owner with the credential in hand, so "web" has no third-party
    # sender for the list to gate (the screen-capture precedent: the
    # owner's own content is never filtered)
    if sender.platform == "web":
        return True
    return listed_contact(contacts, app, sender)


def listed_contact(contacts: ContactsConfig, app: str, sender: Sender) -> bool:
    section = getattr(contacts, app, None)
    rules = list(contacts.allowlist)
    if section is not None:
        rules += section.allowlist
    if app == "whatsapp":
        key = contact(sender.handle)
        return bool(
            key
            and sender.platform == app
            and any(
                (rule.platform == app and contact(rule.handle) == key)
                or (rule.platform == "*" and phone(rule.handle) == key)
                for rule in rules
            )
        )
    sender_norm = normalize_handle(sender.platform, sender.handle)
    sender_bare = _bare(sender.handle)
    for rule in rules:
        if normalize_handle(rule.platform, rule.handle) == sender_norm:
            return True
        if rule.platform == "*" and sender_bare and _bare(rule.handle) == sender_bare:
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


def _matching_update(messages: list[Event | IndexedEvent], item: Commitment) -> str:
    """Require a unique, consecutive pair of sent messages in the same conversation."""
    latest, original = messages[:2]
    update = latest.meta.get("promise_update")
    if (
        not isinstance(update, list)
        or len(update) != 3
        or not all(isinstance(part, str) and part for part in update)
        or latest.meta.get("promise_ids")
        or original.meta.get("promise_ids") != [item.id]
        or latest.occurred_at <= original.occurred_at
        or not original.payload.get("message_id")
        or not latest.payload.get("message_id")
        or original.payload["message_id"] == latest.payload["message_id"]
    ):
        return ""

    def addresses(event, field):
        return {entry.address.casefold() for entry in parse_addresses(event.payload.get(field))}

    if not addresses(original, "to") or any(
        addresses(original, field) != addresses(latest, field) for field in ("sender", "to", "cc")
    ):
        return ""
    action, subject, evidence = update
    if original.meta.get("promise_action") != action:
        return ""
    if not _promise_span(item.text, subject) or not _promise_span(evidence, subject):
        return ""
    if not _promise_span(sent_body(original.payload), item.text):
        return ""
    # Do not assume the newest of several promises about the same object won.
    if any(
        earlier.occurred_at == original.occurred_at
        or (earlier.meta.get("promise_ids") and _promise_span(sent_body(earlier.payload), subject))
        for earlier in messages[2:]
    ):
        return ""
    return _promise_span(sent_body(latest.payload), evidence)


def event_text(event: Event) -> str:
    """The stable string the salience judge and search score against."""
    return json.dumps(event.payload, sort_keys=True, ensure_ascii=False, default=str)


class EventStore:
    whatsapp = None

    def __init__(
        self,
        pool: asyncpg.Pool,
        cipher: Cipher,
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
    ) -> None:
        self._pool = pool
        self._cipher = cipher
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
        self._entities = entities
        self._commitments = commitments
        self._enricher = enricher
        self._facts = facts
        self._enrichment = enrichment

    # -- ingestion ----------------------------------------------------------

    access = None
    learn_threads = False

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
        owner_chat: bool = False,
        whatsapp=None,
        save_original=None,
    ) -> IngestResult:
        if self.access is not None:
            rev, preferences = await self.access.read()
            if revision() is not None and revision() != rev:
                return IngestResult(False, "stale")
            if (
                source not in {"whatsapp", "delivery"}
                and not owner_chat
                and (not preferences.connected or not preferences.personalization)
            ):
                return IngestResult(False, "paused")
            if owner_chat and preferences.restricted:
                return IngestResult(False, "paused")
        else:
            rev = None
        if source == "whatsapp" or (sender and sender.platform == "whatsapp"):
            if source != "whatsapp" or not self.whatsapp or whatsapp is None or owner_chat:
                return IngestResult(False, "filtered:contacts")
            return await self.whatsapp.persist(*whatsapp)
        if (
            not owner_chat
            and sender is not None
            and not is_allowlisted(self._contacts, sender.platform, sender)
        ):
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
        extra.pop("thread_learning", None)
        # Only the ingestion boundary can assert owner authorship. Never
        # accept a promise binding supplied in connector metadata.
        extra.pop("promise_ids", None)
        extra.pop("promise_update", None)
        extra.pop("promise_action", None)
        if (
            self.learn_threads
            and rev
            and preferences.allows("learning")
            and not owner_chat
            and stored_payload.get("thread_id")
        ):
            extra["thread_learning"] = True
        if scope_key():
            await require_access()
            extra["scope"] = scope_key()
        if extra.get("scope"):
            extra["identity"] = json.dumps(
                [extra["scope"], dedup_key or content_hash(kind, stored_payload)]
            )
            dedup_key = extra["identity"]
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
            # that changed the body is still the same message, and the poll
            # and the tool path agree on it. The key is hashed into the tag
            # and never stored; only the HMAC reaches the column.
            dedup_tags = self._cipher.dedup_tags(b"dedup:" + dedup_key.encode("utf-8"))
        else:
            dedup_tags = self._cipher.dedup_tags(canonical_payload(kind, stored_payload))

        async with self._pool.acquire() as conn, conn.transaction():
            with at_revision(rev):
                await guard_write(conn)
            dedup_tag = dedup_tags[0]
            # a forgotten item stays forgotten: the poller re-fetches the same
            # message, and the tombstone is the only thing that can refuse it
            if await conn.fetchval(
                "SELECT 1 FROM forgotten_events WHERE dedup_mac = ANY($1::bytea[])", dedup_tags
            ):
                return IngestResult(stored=False, reason="forgotten")
            row = await conn.fetchrow(
                "INSERT INTO events (payload_enc, meta_enc, key_version,"
                " source_token, dedup_mac, upload_token)"
                " VALUES ($1, $2, $3, $4, $5,$6)"
                " ON CONFLICT (source_token, dedup_mac)"
                " WHERE source_token IS NOT NULL AND dedup_mac IS NOT NULL"
                " DO NOTHING"
                " RETURNING id",
                b"",  # placeholder until the id exists; replaced below, same transaction
                b"",
                self._cipher.key_id,
                self._cipher.blind_token("source", source),
                dedup_tag,
                upload_token(self._cipher, source, kind, extra),
            )
            if row is None:
                if save_original is not None:
                    return await self._retry_upload(conn, source, dedup_tag, save_original)
                return IngestResult(stored=False, reason="duplicate")
            # Commit the owner file and its reference together, never pinning a
            # blob for a tombstone, interrupted analysis or rejected write.
            if save_original is not None and (original := await save_original(conn)):
                stored_payload["media_id"] = original.media_id
            event_id = row["id"]
            if kind in UPLOAD_KINDS and type(mid := stored_payload.get("media_id")) is int:
                await conn.execute(
                    "INSERT INTO media_sources(event_id,media_id) SELECT $1,id FROM media_blobs WHERE id=$2 ON CONFLICT DO NOTHING",
                    event_id,
                    mid,
                )
            blob = self._cipher.encrypt_json(stored_payload, aad=f"events:payload_enc:{event_id}")
            sealed_meta_blob = self._cipher.encrypt_json(
                sealed_meta, aad=f"events:meta_enc:{event_id}"
            )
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
        if extra.get("scope") == "contact" or source == "delivery":
            return IngestResult(stored=True, reason="new", event_id=event_id)
        if self._indexer is not None:
            try:
                with at_revision(rev):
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
        if not extra.get("scope") and (
            self._entities is not None
            or (self._enricher is not None and self._enrichment)
            or self._proactive is not None
        ):
            with at_revision(rev):
                self._spawn_enrichment(event_id, kind, stored_payload, when)
        return IngestResult(stored=True, reason="new", event_id=event_id)

    async def _retry_upload(self, conn, source, tag, save_original):
        """A fresh quote can supply missing bytes after the owner frees space."""
        row = await conn.fetchrow(
            "SELECT id, payload_enc, meta_enc, created_at FROM events "
            "WHERE source_token=$1 AND dedup_mac=$2 FOR UPDATE",
            self._cipher.blind_token("source", source),
            tag,
        )
        if not row:
            return IngestResult(False, "missing")
        event = self._to_event(row)
        if not visible_event(event) or event.source != source or event.kind not in UPLOAD_KINDS:
            return IngestResult(False, "unavailable")
        original = await save_original(conn)
        old = event.payload.get("media_id")
        if original and original.media_id != old:
            if old and await conn.fetchval("SELECT 1 FROM media_blobs WHERE id=$1", old):
                raise ValueError("The original file does not match this message.")
            payload = {**event.payload, "media_id": original.media_id}
            await conn.execute(
                "INSERT INTO media_sources(event_id,media_id) VALUES($1,$2) ON CONFLICT DO NOTHING",
                event.id,
                original.media_id,
            )
            await conn.execute(
                "UPDATE events SET payload_enc=$2 WHERE id=$1",
                event.id,
                self._cipher.encrypt_json(payload, aad=f"events:payload_enc:{event.id}"),
            )
            if self._index is not None and (indexed := self._index.get(event.id)):
                self._index.upsert(replace(indexed, payload=payload))
        return IngestResult(False, "duplicate", event.id)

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
        if self.access and not await self.access.current(revision()):
            return
        extra: dict[str, Any] = {}
        if self._entities is not None:
            try:
                extra.update(await self._link_addresses(event_id, kind, payload))
            except Exception:
                log.warning("entity linking failed for event %s", event_id, exc_info=True)
        if self._enricher is not None and self._enrichment:
            try:
                result = await self._enricher.enrich(
                    enrichment_text(kind, payload),
                    occurred_at=occurred_at,
                    sent_mail=kind == MAIL_KIND
                    and bool(payload.get("thread_id") and sent_body(payload)),
                )
            except Exception:
                log.warning("enrichment failed for event %s", event_id, exc_info=True)
                result = None
            if self.access and not await self.access.current(revision()):
                return
            if result is not None:
                extra.update(result.to_extra())
                reminder = kind == "chat_message" and is_reminder_request(
                    str(payload.get("text") or "")
                )
                if self._commitments is not None and result.commitments and not reminder:
                    candidates = await self._supported_commitments(event_id, result)
                    saved = await self._commitments.add_many(
                        [
                            {
                                "kind": commitment.kind,
                                "text": commitment.text,
                                "due_at": commitment.due_at,
                            }
                            for commitment in candidates
                        ],
                        source_event_id=event_id,
                        counterparty_identity_id=_first(extra.get("entities")),
                        urgency=result.urgency,
                        thread_id=str(payload.get("thread_id") or ""),
                        document=_document_name(payload),
                        media_id=_int_or_none(payload.get("media_id")),
                    )
                    undated = [c.id for c in saved if c.kind == "promise" and not c.due_at]
                    if undated:
                        extra["promise_ids"] = undated
                        if result.promise_action:
                            extra["promise_action"] = result.promise_action
                if result.promise_update and self._commitments is not None:
                    action, subject, evidence = result.promise_update
                    try:
                        event = await self.get(event_id)
                        words = await self._owner_words(event) if event else ""
                        span = _promise_span(words, evidence)
                        if span and _promise_span(span, subject):
                            extra["promise_update"] = [action, subject, span]
                    except Exception:
                        log.warning("Could not verify a possible update in event %s", event_id)
                if self._facts is not None and result.facts:
                    await self._consolidate_facts(result.facts, event_id, kind == "chat_message")
                if result.noise and self._indexer is not None:
                    # a noise event keeps its one-line summary instead of a
                    # chunk per paragraph, so it stops winning retrieval
                    try:
                        await self._indexer.replace_with_summary(
                            event_id, result.summary or str(payload.get("subject") or "")
                        )
                    except Exception:
                        log.warning("could not collapse noise event %s", event_id, exc_info=True)
        if self.access and not await self.access.current(revision()):
            return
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

    async def _consolidate_facts(
        self, candidates: list[ExtractedFact], event_id: int, conversation: bool
    ) -> None:
        """Fold the classifier's candidate claims into the facts layer.

        One bad candidate never costs the others, and the event id is the
        mandatory provenance. An extracted subject is a label, not a
        verified identity binding, even when it names the owner.
        """
        assert self._facts is not None
        for candidate in candidates:
            try:
                subject = candidate.subject
                if subject.strip().casefold() in OWNER_LABELS:
                    subject = "user"
                await self._facts.consolidate(
                    subject_identity_id=None,
                    subject=subject,
                    key=candidate.key,
                    value=candidate.value,
                    type=candidate.type,
                    provenance=[event_id],
                    trusted=False,
                    inferred=conversation,
                )
            except Exception:
                log.warning("could not consolidate a fact from event %s", event_id)

    async def merge_meta(
        self,
        event_id: int,
        extra: dict[str, Any],
        *,
        salience: float | None = None,
        memorable: bool | None = None,
    ) -> None:
        """Fold fields into one event's sealed meta, under one lock.

        Salience and enrichment both read-modify-write that single blob, so
        they share this method rather than each re-implementing the merge —
        otherwise whichever writer finished second would silently erase the
        other's fields.
        """
        async with self._meta_lock:
            current = await self.get(event_id)
            if current is None or current.source == "whatsapp":
                return
            merged = {**current.meta, **extra}
            score = current.salience_score if salience is None else float(salience)
            keep = current.memorable if memorable is None else bool(memorable)
            sealed_meta = {
                "source": current.source,
                "kind": current.kind,
                "occurred_at": current.occurred_at.isoformat(),
                "salience": score,
                "memorable": keep,
                "extra": merged,
            }
            await self._pool.execute(
                "UPDATE events SET meta_enc = $1, key_version = $2 WHERE id = $3",
                self._cipher.encrypt_json(sealed_meta, aad=f"events:meta_enc:{event_id}"),
                self._cipher.key_id,
                event_id,
            )
            if self._index is not None:
                self._index.update_salience(event_id, score, keep, merged)

    # -- reads ----------------------------------------------------------------

    async def get(self, event_id: int) -> Event | None:
        if self._index is not None:
            indexed = self._index.get(event_id)
            if indexed is not None:
                return (
                    self._from_index(indexed)
                    if not in_model_context() or visible_event(indexed)
                    else None
                )
        row = await self._pool.fetchrow(
            "SELECT id, payload_enc, meta_enc, created_at FROM events WHERE id = $1",
            event_id,
        )
        if row is None:
            return None
        event = self._to_event(row)
        if in_model_context() and not visible_event(event):
            return None
        if event.source == "whatsapp":
            return await self.whatsapp.read(event_id) if self.whatsapp else None
        return event

    async def known_message(self, source, dedup_key):
        """Skip costly attachment work for overlapping polls and forgotten mail."""
        return await self._pool.fetchval(
            "SELECT EXISTS(SELECT FROM events WHERE source_token=$1 AND dedup_mac=ANY($2::bytea[]))"
            " OR EXISTS(SELECT FROM forgotten_events WHERE dedup_mac=ANY($2::bytea[]))",
            self._cipher.blind_token("source", source),
            self._cipher.dedup_tags(b"dedup:" + dedup_key.encode()),
        )

    async def contact_messages(self, event_id=None):
        """Read sealed source rows only for the private attachment resolver."""
        if self.access:
            rev, prefs = await self.access.read()
            if prefs.restricted or rev != revision():
                return
        sources = [
            self._cipher.blind_token("source", name) for name in ("telegram", "gmail", "whatsapp")
        ]
        before = 2**63 - 1
        while True:
            rows = await self._pool.fetch(
                "SELECT id, payload_enc, meta_enc, created_at FROM events WHERE source_token = ANY($1::bytea[]) AND ($2::bigint IS NULL OR id=$2) AND id<$3 ORDER BY id DESC LIMIT 128",
                sources,
                event_id,
                before,
            )
            if not rows:
                return
            before = rows[-1]["id"]
            for row in rows:
                event = self._to_event(row)
                if event.source == "whatsapp":
                    if self.whatsapp and self.whatsapp.visible(event.meta):
                        yield event
                    continue
                if event.kind == MAIL_KIND and event.source == MAIL_SOURCE:
                    sender = Sender(platform="email", handle=event.meta.get("from_address", ""))
                elif event.kind == "chat_message" and event.meta.get("scope") == "contact":
                    sender = Sender(
                        platform=event.source,
                        handle=event.payload.get(SENDER_KEY, {}).get("handle", ""),
                    )
                else:
                    continue
                if sender.handle and listed_contact(self._contacts, event.source, sender):
                    yield event

    def visible_sources(self, ids):
        if not ids or not in_model_context():
            return True
        return bool(self._index and self._index.visible_sources(ids))

    async def _supported_commitments(
        self, event_id: int, reading: Enrichment
    ) -> list[ExtractedCommitment]:
        """A classifier can interpret words, but cannot attest to who said them."""
        items = reading.commitments
        if not any(item.kind == "promise" for item in items):
            return items
        words = ""
        if not reading.noise and (event := await self.get(event_id)) is not None:
            try:
                words = await self._owner_words(event)
            except Exception:
                log.warning("Cannot verify the author of event %s", event_id)
        # When the same evidence is also classified as an owner policy,
        # it is not an unambiguous task. Keep independent promises intact.
        policies = [
            fact.value
            for fact in reading.facts
            if fact.type in {"rule", "policy"} and fact.subject.casefold() in OWNER_LABELS
        ]
        supported = []
        for item in items:
            if item.kind != "promise":
                supported.append(item)
                continue
            span = _promise_span(words, item.text)
            if span and not any(_promise_span(policy, span) for policy in policies):
                supported.append(replace(item, text=span))
        # Deduplicate after restoring original case. A dated reminder wins
        # over a second undated reading of the same promise.
        dated = {item.text for item in supported if item.kind == "promise" and item.due_at}
        return [
            item
            for item in dict.fromkeys(supported)
            if item.kind != "promise" or item.due_at is not None or item.text not in dated
        ]

    async def _owner_words(self, event: Event | IndexedEvent) -> str:
        """Return only the owner's unquoted words, never a subject or quoted reply."""
        if event.meta.get("scope") or event.meta.get("imported") or event.noise:
            return ""
        if event.source != MAIL_SOURCE or event.kind != MAIL_KIND or not self._entities:
            return ""
        senders = parse_addresses(event.payload.get("sender"))
        if len(senders) != 1 or not await self._entities.is_owner_address(
            "email", senders[0].address
        ):
            return ""
        return sent_body(event.payload)

    async def promise_updates(self, items: list[Commitment]) -> dict[int, dict[str, Any]]:
        """Rebuild possible resolutions from current sources. Never change task status."""
        candidates = {
            item.source_event_id: item
            for item in items
            if item.kind == "promise"
            and item.status == OPEN
            and item.due_at is None
            and item.thread_id.strip()
            and item.source_event_id
        }
        if not self._enrichment or not candidates:
            return {}
        if self.access:
            rev, prefs = await self.access.read()
            if prefs.restricted:
                return {}
        # Include ordinary sent replies even if they weren't salient enough for
        # a suggestion. Both sources must still be present in this bounded view.
        recent = self._index.recent(50) if self._index is not None else await self.recent(50)
        if not any(event.meta.get("promise_update") for event in recent):
            return {}
        threads = {item.thread_id for item in candidates.values()}
        grouped = {}
        for event in recent:
            thread = event.payload.get("thread_id")
            if not isinstance(thread, str) or thread not in threads or not visible_event(event):
                continue
            if await self._owner_words(event):
                grouped.setdefault(thread, []).append(event)
        found = {}
        for messages in grouped.values():
            # A later correction or an ambiguous sequence defeats the hint.
            messages.sort(key=lambda event: event.occurred_at, reverse=True)
            if len(messages) < 2:
                continue
            latest, original = messages[:2]
            item = candidates.get(original.id)
            if item and (evidence := _matching_update(messages, item)):
                found[item.id] = {"id": latest.id, "plain": evidence}
        if self.access and not await self.access.current(rev):
            return {}
        return found

    async def open_promises(self, events: Iterable[Event]) -> list[tuple[Event, int, str]]:
        """Match sealed enrichment bindings to their still-open commitments in one read."""
        if not self._commitments or not self._enrichment:
            return []
        sources = {
            event.id: event
            for event in events
            if event.memorable and event.meta.get("promise_ids") and visible_event(event)
        }
        if not sources:
            return []
        found = []
        promises = await self._commitments.open_promises(list(sources))
        updates = await self.promise_updates(promises)
        for item in promises:
            if item.id in updates:
                continue
            event = sources[item.source_event_id]
            if item.id in event.meta["promise_ids"] and _promise_span(
                await self._owner_words(event), item.text
            ):
                found.append((event, item.id, item.text))
        return found

    async def recent_memorable(self, limit: int = 50, hours: float | None = None) -> list[Event]:
        if self._index is not None:
            since = datetime.now(UTC) - timedelta(hours=hours) if hours is not None else None
            if since is not None:
                await self._index.ensure_since(
                    self._pool, self._cipher, since, batch=self._cold_batch
                )
            events = self._index.recent_memorable(limit * 4)
            if since is not None:
                events = [event for event in events if event.occurred_at >= since]
            return [self._from_index(event) for event in events if visible_event(event)][:limit]
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events WHERE NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE event_id=events.id) ORDER BY id DESC LIMIT $1",
            limit * 8,
        )
        since = datetime.now(UTC) - timedelta(hours=hours) if hours is not None else None
        events = [self._to_event(row) for row in rows]
        events = [event for event in events if event.memorable and visible_event(event)]
        if since is not None:
            events = [event for event in events if event.occurred_at >= since]
        events.sort(key=lambda event: event.occurred_at, reverse=True)
        return events[:limit]

    async def count_recent(self, source: str, hours: float = 1.0) -> int:
        if self._index is not None:
            since = datetime.now(UTC) - timedelta(hours=hours)
            await self._index.ensure_since(self._pool, self._cipher, since, batch=self._cold_batch)
            return self._index.count_since(source, since)
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events WHERE NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE event_id=events.id) ORDER BY id DESC LIMIT 5000"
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
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events"
            " WHERE id > $1 ORDER BY id LIMIT $2",
            after_id,
            limit,
        )
        result = []
        latest = {}
        for row in rows:
            event = self._to_event(row)
            if event.source == "whatsapp":
                live = (
                    not event.meta.get("imported", True)
                    and self.whatsapp
                    and self.whatsapp.visible(event.meta)
                )
                if live:
                    chat = event.meta["conversation"]["chat"]
                    if chat in latest:
                        latest[chat]["coalesced"] = True
                    latest[chat] = meta = {"imported": False}
                else:
                    meta = {"imported": True}
                event = Event(
                    event.id,
                    "whatsapp",
                    "message",
                    event.occurred_at,
                    {"text": "New WhatsApp activity."} if live else {},
                    0,
                    False,
                    meta,
                )
            result.append(event)
        return result

    async def max_id(self) -> int:
        if self.whatsapp is None and self._index is not None and self._index.max_id:
            return self._index.max_id
        return await self._pool.fetchval("SELECT COALESCE(MAX(id), 0) FROM events")

    async def owner_uploads(self, refs):
        scope = current_scope()
        if not scope or scope.surface != "telegram" or not refs:
            return []
        tags = [
            self._cipher.blind_token("upload.message", json.dumps([scope.surface, scope.key, ref]))
            for ref in refs
        ]
        rows = await self._pool.fetch(
            "SELECT id,payload_enc,meta_enc,created_at FROM events WHERE upload_token=ANY($1::bytea[]) ORDER BY id DESC",
            tags,
        )
        return [
            event
            for row in rows
            if (event := self._to_event(row)).source == scope.surface
            and event.kind in UPLOAD_KINDS
            and event.meta.get("scope") == scope.key
            and event.meta.get("source_message") in refs
        ]

    async def whatsapp_uploads(self, refs):
        """Resolve exact message bindings even outside the recent upload index."""
        if not scope_key() or not refs:
            return []
        tags = [
            tag
            for ref in refs
            for tag in self._cipher.dedup_tags(
                b"dedup:" + json.dumps([scope_key(), f"owner-upload:{ref}"]).encode()
            )
        ]
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events "
            "WHERE source_token=$1 AND dedup_mac=ANY($2::bytea[])",
            self._cipher.blind_token("source", "whatsapp_upload"),
            tags,
        )
        return [self._to_event(row) for row in rows]

    async def preview_colors(self, ids):
        """Read only already scoped, encrypted previews. Never rewrite an old event."""
        import base64

        from ..media.reader import decode
        from .crypto import CryptoError

        rows = await self._pool.fetch(
            "SELECT media_id,report_enc FROM media_jobs WHERE media_id=ANY($1::bigint[]) AND report_enc IS NOT NULL",
            list(ids),
        )
        result = {}
        for row in rows:
            mid = row["media_id"]
            try:
                report = self._cipher.decrypt_json(row["report_enc"], f"media_jobs:{mid}")
                if "colors" not in report and report.get("image"):
                    data = base64.b64decode(report["image"], validate=True)
                    report = await decode(data, "picture", palette=True)
                if report.get("colors"):
                    result[mid] = report["colors"]
            except (CryptoError, ValueError):
                continue
        return result

    async def existing_media(self, ids):
        rows = await self._pool.fetch(
            "SELECT id FROM media_blobs WHERE id=ANY($1::bigint[])", list(ids)
        )
        return {row["id"] for row in rows}

    async def upload_revisions(self, rev):
        if rev is None:
            return (None,)
        first = await self._pool.fetchval(
            "SELECT upload_revision FROM memory_access WHERE id=1 AND revision=$1", rev
        )
        return range(first if first is not None else rev, rev + 1)

    async def matching_uploads(self, question, refs, revisions, *, rank_chunks=None):
        from ..media.library import archive

        return await archive(self, question, refs, revisions, rank_chunks=rank_chunks)

    async def recent_uploads(self):
        """Only owner files in the current file scope, newest first."""
        if not scope_key():
            return []
        if self._index is not None:
            return self._index.recent_uploads(UPLOAD_KINDS)
        return [
            e for e in await self.recent(limit=200) if e.kind in UPLOAD_KINDS and visible_upload(e)
        ][:16]

    async def recent(self, limit: int = 50, offset: int = 0) -> list[Event]:
        """Newest events, memorable or not — the web feed's source."""
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events WHERE NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE event_id=events.id) ORDER BY id DESC"
            " LIMIT $1 OFFSET $2",
            limit,
            max(0, offset),
        )
        return [self._to_event(r) for r in rows]

    async def count_memorable_since(self, since: datetime) -> int:
        if self._index is not None:
            await self._index.ensure_since(self._pool, self._cipher, since, batch=self._cold_batch)
            return self._index.count_memorable_since(since)
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events WHERE NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE event_id=events.id) ORDER BY id DESC LIMIT 5000"
        )
        count = 0
        for row in rows:
            event = self._to_event(row)
            if event.memorable and event.occurred_at >= since and visible_event(event):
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
        try:
            return self._from_index(decode_event_row(self._cipher, row))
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
