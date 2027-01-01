"""Inspection and forgetting — the read view and every destructive action.

One object owns "what do you remember?" and "forget that", so no route or
tool invents its own delete. Forgetting an event is the primary unit: the
sealed row goes, its chunks go, the resident index and the lexical index
drop it in the same breath, any commitment it produced is cancelled, any
claim it supported is superseded, and a tombstone keeps the next poll from
storing the same message again.

The inspection half never reads sealed text into a list and never returns
JSON: each item is one plain sentence built here, so the panel and the model
both render what a person would say. Counts come from the resident index and
from plaintext columns only.

Every action is audited. The row carries ids and counts, never words.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import asyncpg

from ..authz.audit import AuditLog
from ..scope import owner_source
from .access import at_revision
from .commitments import CANCELLED
from .crypto import Cipher
from .events import Event, EventStore
from .facts import Facts
from .indexes import MemoryIndex
from .lexical import LexicalIndex
from .mail import MAIL_KIND, parse_addresses
from .storage import MemoryAccess, lock_media, release_file
from .summaries import DAILY, THREAD, WEEKLY, Summaries

log = logging.getLogger("aether.memory.control")

# the panel's one line per item: long enough to recognise, short enough to read
_LABEL_CHARS = 140


@dataclass
class ForgetReport:
    """What one forget did — `found` false is a quiet no-op, not an error."""

    found: bool
    kind: str = ""
    label: str = ""
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def note(self) -> str:
        return self.label or "Nothing to forget."


def _clip(text: str, limit: int = _LABEL_CHARS) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[:limit].rstrip() + "…"


def describe_event(
    event: Event | None, *, kind: str = "", payload: dict[str, Any] | None = None
) -> str:
    """One remembered item as a person would say it, never its JSON.

    `kind`/`payload` are the fallback when the event is no longer resident
    (the row is being deleted, so the caller may only hold its decrypted
    payload). A mail names its sender and subject; a message quotes a line;
    a document names its file. Anything else is "a remembered item".
    """
    if event is not None:
        kind = event.kind or kind
        payload = event.payload or payload or {}
    payload = payload or {}
    if event and event.source == "whatsapp":
        return "WhatsApp · " + _clip(
            str(payload.get("text") or payload.get("description") or "Attachment"), 120
        )
    if kind == MAIL_KIND:
        who = _sender_name(payload.get("sender"))
        subject = _clip(str(payload.get("subject") or ""), 80)
        if who and subject:
            return f"an email from {who} about {subject}"
        if who:
            return f"an email from {who}"
        if subject:
            return f"an email about {subject}"
        return "an email"
    if kind == "chat_message":
        said = _clip(str(payload.get("text") or ""), 80)
        return f"a message saying “{said}”" if said else "a message"
    if kind == "shared_doc":
        name = _clip(str(payload.get("filename") or ""), 80)
        return f"the document {name}" if name else "a shared document"
    if kind == "shared_image":
        name = _clip(str(payload.get("filename") or ""), 80)
        return f"the picture {name}" if name else "a shared picture"
    if kind in ("shared_audio", "shared_video"):
        name = _clip(str(payload.get("filename") or ""), 80)
        noun = "voice note" if kind == "shared_audio" else "video"
        return f"the {noun} {name}" if name else f"a shared {noun}"
    if kind == "screen_capture":
        return "a screen capture"
    summary = _clip(str(payload.get("summary") or ""), 80)
    return f"a remembered item about {summary}" if summary else "a remembered item"


def _sender_name(raw: Any) -> str:
    parsed = parse_addresses(raw)
    if parsed:
        return parsed[0].name or parsed[0].address
    return ""


class MemoryControl:
    """The owner's view of memory, and the only way anything is forgotten."""

    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        cipher: Cipher,
        audit: AuditLog,
        events: EventStore,
        index: MemoryIndex,
        lexical: LexicalIndex,
        vectors: Any = None,
        facts: Facts | None = None,
        commitments: Any = None,
        summaries: Summaries | None = None,
        alerts: Any = None,
        memory: Any = None,
        embedding_model: str = "",
    ) -> None:
        self._pool = pool
        self.access = MemoryAccess(pool, cipher)
        self._cipher = cipher
        self._audit = audit
        self._events = events
        self._index = index
        self._lexical = lexical
        self._vectors = vectors
        self._facts = facts
        self._commitments = commitments
        self._summaries = summaries
        self._alerts = alerts
        self._memory = memory
        self._embedding_model = embedding_model

    # -- inspection ---------------------------------------------------------

    async def items(self, *, query: str = "", limit: int = 30) -> list[dict[str, Any]]:
        """The remembered items, newest first — or what a search finds.

        A search rides the lexical index (the same one retrieval uses), so the
        panel and the agent agree about what is findable. Each result is one
        plain sentence; the raw id travels only as the row's handle.
        """
        limit = max(1, min(limit, 100))
        found: list[Any] = []
        if query.strip():
            try:
                hits = self._lexical.search(query, limit=limit)
            except Exception:
                log.warning("memory inspection search failed", exc_info=True)
                hits = []
            seen: set[int] = set()
            for hit in hits:
                event = self._index.get(hit.event_id)
                if event is None or event.id in seen:
                    continue
                seen.add(event.id)
                found.append(event)
        else:
            found = self._index.recent(limit)
        if query.strip() and (sync := getattr(self._events, "whatsapp", None)):
            found = (await sync.search(query, limit) + found)[:limit]
        return [self._item(event) for event in found]

    async def claims(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """The active claims and open promises, each with its own Forget."""
        out: list[dict[str, Any]] = []
        if self._facts is not None:
            facts = await self._facts.review(limit)
            sources = {}
            ids = {i for fact in facts for i in fact.provenance}
            if ids:
                rows = await self._pool.fetch(
                    "SELECT id,payload_enc,meta_enc,created_at FROM events WHERE id=ANY($1::bigint[]) AND NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE event_id=events.id)",
                    list(ids),
                )
                sources = {row["id"]: describe_event(self._events._to_event(row)) for row in rows}
            for fact in facts:
                who = fact.subject or "Unknown subject"
                label = (
                    "Confirmed fact"
                    if fact.origin == "statement" and fact.status == "active"
                    else "Needs review"
                )
                if fact.origin == "outside":
                    label += " · Outside claim"
                elif fact.origin == "inference":
                    label += " · Possible pattern"
                out.append(
                    {
                        "id": fact.id,
                        "kind": "fact",
                        "plain": f"{label}: {who} — {fact.key}: {fact.value}",
                        "sources": [
                            {"id": i, "plain": sources[i]} for i in fact.provenance if i in sources
                        ],
                    }
                )
        if self._commitments is not None:
            commitments = await self._commitments.list_open(limit=limit)
            updates = await self._events.promise_updates(commitments)
            for commitment in commitments:
                out.append(
                    {
                        "id": commitment.id,
                        "kind": "commitment",
                        **({"update": updates[commitment.id]} if commitment.id in updates else {}),
                        "plain": _clip(f"{commitment.kind}: {commitment.text}"),
                    }
                )
        if self._summaries is not None:
            for kind in (DAILY, WEEKLY, THREAD):
                try:
                    rows = await self._summaries.recent(
                        kind, limit=min(limit, 10) if kind == THREAD else limit
                    )
                except Exception:
                    rows = []
                sources = {}
                if kind == THREAD and rows:
                    ids = {i for row in rows for i in row.source_event_ids}
                    originals = await self._pool.fetch(
                        "SELECT id,payload_enc,meta_enc,created_at FROM events WHERE id=ANY($1::bigint[]) AND NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE event_id=events.id)",
                        list(ids),
                    )
                    for row in originals:
                        event = self._events._to_event(row)
                        if owner_source(event.source, event.kind) and not event.meta.get("scope"):
                            sources[event.id] = describe_event(event)
                for summary in rows:
                    if kind == THREAD and (
                        not summary.source_event_ids
                        or not sources.keys() >= set(summary.source_event_ids)
                    ):
                        continue
                    item = {
                        "id": summary.id,
                        "kind": "summary",
                        "plain": _clip(f"{kind} summary: {summary.text}"),
                    }
                    if kind == THREAD:
                        item["sources"] = [
                            {"id": i, "plain": sources[i]} for i in summary.source_event_ids
                        ]
                    out.append(item)
        out.extend(await self.access.evidence.inspect())
        return out

    async def revise_profile(self, workspace, *, expected, version, position, text, claim=None):
        if not text and (position is None or claim is not None):
            raise ValueError("Choose a profile entry to remove.")
        async with self.access.change(expected=expected, invalidate=True, profile=True) as conn:
            if claim is not None:
                await self._facts.resolve(conn, claim)
            with at_revision(expected + 1):
                await workspace.revise(
                    conn, version=version, position=position, text=text, claim=claim
                )
        await self._audit.append(
            actor="owner",
            tool_name="profile",
            decision="allow",
            params={"claim": claim},
            outcome="Updated the owner profile." if text else "Removed a profile entry.",
        )

    async def overview(self) -> dict[str, Any]:
        """The status line: how much is resident, what is on, how search works."""
        counts = await self._pool.fetchrow("""SELECT (SELECT count(*) FROM memory_chunks) AS chunks,
            (SELECT COALESCE(sum(octet_length(body_enc)),0) FROM summaries) AS summary_bytes,
            (SELECT COALESCE(sum(octet_length(body_enc)),0) FROM work_items) +
            COALESCE((SELECT octet_length(attention_enc) FROM memory_access WHERE id=1),0) AS work_bytes,
            COALESCE(sum(octet_length(body_enc)+32*cardinality(exchange_tokens)),0) AS evidence_bytes
            FROM work_evidence WHERE expires_at>clock_timestamp()""")
        facts = 0
        if self._facts is not None:
            try:
                facts = len(await self._facts.active())
            except Exception:
                facts = 0
        commitments = 0
        if self._commitments is not None:
            try:
                commitments = len(await self._commitments.list_open(limit=200))
            except Exception:
                commitments = 0
        alerts = 0
        if self._alerts is not None:
            try:
                alerts = await self._alerts.active_count()
            except Exception:
                alerts = 0
        semantic = bool(getattr(self._vectors, "enabled", False))
        return {
            "resident_events": len(self._index),
            "indexed_chunks": counts["chunks"],
            "summary_bytes": counts["summary_bytes"],
            "work_bytes": counts["work_bytes"],
            "temporary_source_bytes": counts["evidence_bytes"],
            "active_facts": facts,
            "open_commitments": commitments,
            "active_alerts": alerts,
            "semantic_search": {
                "on": semantic,
                "model": self._embedding_model if semantic else "",
                "note": "" if semantic else "Search by meaning is off; keyword search still works.",
            },
            "flags": {
                "enrichment": bool(getattr(self._memory, "enrichment", False)),
                "query_pipeline": bool(getattr(self._memory, "query_pipeline", False)),
                "summaries": bool(getattr(self._memory, "summaries", False)),
            },
        }

    def _item(self, event: Event) -> dict[str, Any]:
        return {
            "id": event.id,
            "kind": event.kind,
            "source": event.source,
            "at": event.occurred_at.isoformat(),
            "plain": describe_event(event),
        }

    # -- forgetting ---------------------------------------------------------

    async def forget_event(self, event_id: int, *, actor: str = "owner") -> ForgetReport:
        """Forget one remembered item and every consequence of it.

        The row is deleted, but only after its chunks, its promises and the
        claims it supported are ended and its pointers are saved — otherwise
        the cascade would take the evidence the audit trail needs.
        """
        event = await self._events.get(event_id)
        if event and event.source == "whatsapp":
            await self.access.invalidate()
            removed = await self._events.whatsapp.delete(event_id=event_id)
            await self._audit_forget("event", event_id, actor, "Forgot a WhatsApp message")
            return ForgetReport(
                found=bool(removed), kind="event", label="Forgot a WhatsApp message."
            )
        if event is None:
            return ForgetReport(found=False)
        label = f"Forgot {describe_event(event)}."

        async with self.access.change(invalidate=True) as conn:
            row = await conn.fetchrow(
                "SELECT source_token,dedup_mac FROM events WHERE id=$1 FOR UPDATE", event_id
            )
            if not row:
                return ForgetReport(found=False)
            if row["dedup_mac"] is not None:
                await conn.execute(
                    "INSERT INTO forgotten_events (dedup_mac,source_token) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                    row["dedup_mac"],
                    row["source_token"],
                )
            chunks = await conn.fetchval(
                "SELECT count(*) FROM memory_chunks WHERE event_id=$1", event_id
            )
            commitments = len(
                await conn.fetch(
                    "UPDATE commitments SET status='cancelled' WHERE source_event_id=$1 AND status='open' RETURNING id",
                    event_id,
                )
            )
            await conn.execute("DELETE FROM alert_notifications WHERE event_id=$1", event_id)
            facts, summaries = await self._dependents(conn, event_id)
            await conn.execute(
                "UPDATE facts SET status='superseded' WHERE id=ANY($1::bigint[])", facts
            )
            await conn.execute("DELETE FROM summaries WHERE id=ANY($1::bigint[])", summaries)
            facts = len(facts)
            if event.kind == "chat_message" and (key := event.meta.get("scope")):
                await self._forget_transcript(conn, event, key)
            await conn.execute("DELETE FROM events WHERE id=$1", event_id)
            if event.source == "whatsapp_upload":
                await self._forget_file_focus(conn, event)
            if (
                event.source in ("whatsapp_upload", "telegram")
                and event.kind in ("shared_image", "shared_doc", "shared_audio", "shared_video")
                and (media_id := event.payload.get("media_id"))
            ):
                await self._release_upload(conn, media_id, event.source)
        if event.source == "whatsapp_upload" and self._events.whatsapp:
            self._events.whatsapp.invalidate_history()
            self._events.whatsapp.resume_downloads()
        self._index.remove(event_id)
        self._lexical.remove_event(event_id)
        if self._vectors is not None:
            self._vectors.evict(event_id)
        await self._audit_forget(
            "event",
            event_id,
            actor,
            f"forgot one item ({chunks} chunks, {commitments} promises, {facts} claims)",
        )
        return ForgetReport(
            found=True,
            kind="event",
            label=label,
            counts={"chunks": chunks, "commitments": commitments, "facts": facts},
        )

    async def _forget_file_focus(self, conn, event):
        # File references are private and can repeat on different links. Match
        # both the encrypted upload scope and the exact source, never prose.
        scope = event.meta.get("scope")
        source = event.payload.get("source_message")
        if not scope or not source:
            return
        async for row in conn.cursor(
            "SELECT id,payload_enc FROM chat_messages WHERE surface_token=$1 AND direction='out'",
            self._cipher.blind_token("source", "whatsapp"),
        ):
            payload = self._cipher.decrypt_json(
                row["payload_enc"], f"chat_messages:payload_enc:{row['id']}"
            )
            focus = payload.get("file_focus", {})
            if focus.get("file_scope") == scope and source in focus["files"]:
                await conn.execute("DELETE FROM chat_messages WHERE id=$1", row["id"])

    async def _release_upload(self, conn, media_id, source):
        # Different owner messages can share a blob. References are sealed, so
        # only an explicit Forget pays for this scan, not every download.
        await lock_media(conn)
        if await conn.fetchval("SELECT 1 FROM media_sources WHERE media_id=$1", media_id):
            return
        token = self._cipher.blind_token("source", source)
        if not await conn.fetchval(
            "SELECT 1 FROM media_blobs WHERE id=$1 AND origin_token=$2", media_id, token
        ):
            return
        async for row in conn.cursor(
            "SELECT id,payload_enc FROM events WHERE source_token=$1", token
        ):
            payload = self._cipher.decrypt_json(
                row["payload_enc"], f"events:payload_enc:{row['id']}"
            )
            if payload.get("media_id") == media_id:
                return
        await release_file(conn, media_id)

    async def forget_evidence(self, item_id: int, *, actor: str = "owner") -> ForgetReport:
        async with self.access.change(invalidate=True) as conn:
            found = await conn.fetchval(
                "DELETE FROM work_evidence WHERE id=$1 RETURNING id", item_id
            )
        if not found:
            return ForgetReport(False)
        await self._audit_forget("evidence", item_id, actor, "Removed temporary source.")
        return ForgetReport(True, "evidence", "Forgot the temporary source.")

    async def forget_fact(self, fact_id: int, *, actor: str = "owner") -> ForgetReport:
        if self._facts is None:
            return ForgetReport(found=False)
        fact = await self._facts.get(fact_id)
        if fact is None:
            return ForgetReport(found=False)
        async with self.access.change(invalidate=True) as conn:
            result = await conn.execute(
                "UPDATE facts SET status='forgotten' WHERE id=$1 AND status <> 'forgotten'", fact_id
            )
        if not result.endswith(" 1"):
            return ForgetReport(found=False)
        await self._audit_forget("fact", fact_id, actor, "forgot one claim")
        return ForgetReport(
            found=True,
            kind="fact",
            label=f"Forgot the claim about {_clip(fact.key, 60)}.",
            counts={"facts": 1},
        )

    async def keep_commitment(self, commitment_id: int, update_id: int) -> bool:
        """Reject only the reviewed inference; never reopen a closed responsibility."""
        if self._commitments is None or not (item := await self._commitments.get(commitment_id)):
            return False
        updates = await self._events.promise_updates([item])
        if updates.get(item.id, {}).get("id") != update_id:
            return False
        await self._events.merge_meta(update_id, {"promise_update": None})
        return True

    async def complete_commitment(self, commitment_id: int) -> bool:
        """Close the local responsibility, not its source or any linked work."""
        if self._commitments is None:
            return False
        return await self._commitments.resolve(commitment_id, actor="owner")

    async def forget_commitment(self, commitment_id: int, *, actor: str = "owner") -> ForgetReport:
        if self._commitments is None:
            return ForgetReport(found=False)
        commitment = await self._commitments.get(commitment_id)
        if commitment is None:
            return ForgetReport(found=False)
        async with self.access.change(invalidate=True) as conn:
            result = await conn.execute(
                "UPDATE commitments SET status=$1 WHERE id=$2 AND status<>$1",
                CANCELLED,
                commitment_id,
            )
        if not result.endswith(" 1"):
            return ForgetReport(found=False)
        await self._audit_forget("commitment", commitment_id, actor, "forgot one commitment")
        return ForgetReport(
            found=True,
            kind="commitment",
            label=f"Forgot the promise: {_clip(commitment.text)}",
            counts={"commitments": 1},
        )

    async def forget_summary(self, summary_id: int, *, actor: str = "owner") -> ForgetReport:
        if self._summaries is None:
            return ForgetReport(found=False)
        summary = await self._summaries.by_id(summary_id)
        if summary is None:
            return ForgetReport(found=False)
        async with self.access.change(invalidate=True) as conn:
            await conn.execute(
                "INSERT INTO forgotten_events (dedup_mac,source_token) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                self._summaries.markers(summary.kind, summary.period)[0],
                self._cipher.blind_token("source", "summary"),
            )
            result = await conn.execute("DELETE FROM summaries WHERE id=$1", summary_id)
        if not result.endswith(" 1"):
            return ForgetReport(found=False)
        await self._audit_forget("summary", summary_id, actor, "forgot one summary")
        return ForgetReport(
            found=True,
            kind="summary",
            label="Forgot that summary.",
            counts={"summaries": 1},
        )

    # -- internals ----------------------------------------------------------

    async def _forget_transcript(self, conn, event, key):
        # Scoped chat events seal [scope, inbound_key(...)] in their metadata.
        # Use the original exchange, not matching prose or a chat label.
        scope_token = self._cipher.blind_token("chat.scope", key)
        try:
            scope, identity = json.loads(event.meta["identity"])
            surface, chat, exchange = json.loads(identity)
        except (ValueError, KeyError, TypeError):
            exchange = None
        if (
            exchange
            and scope == key
            and surface == event.source
            and chat == event.payload.get("chat_ref")
        ):
            await conn.execute(
                "DELETE FROM work_evidence WHERE $1=ANY(exchange_tokens)",
                self._cipher.blind_token("evidence.exchange", key + exchange),
            )
            await conn.execute(
                "DELETE FROM chat_messages WHERE scope_token=$1 AND exchange_token=$2",
                scope_token,
                self._cipher.blind_token("chat.exchange", key + exchange),
            )
            return
        # Legacy scoped rows without an exchange cannot be attributed exactly.
        # Retire ambiguous matches from recall but preserve owner inspection.
        matches = []
        async for chat in conn.cursor(
            "SELECT id,payload_enc FROM chat_messages WHERE scope_token=$1 AND direction='in'",
            scope_token,
        ):
            payload = self._cipher.decrypt_json(
                chat["payload_enc"], aad=f"chat_messages:payload_enc:{chat['id']}"
            )
            if payload.get("text") == event.payload.get("text"):
                matches.append(chat["id"])
        if len(matches) == 1:
            await conn.execute("DELETE FROM chat_messages WHERE id=$1", matches[0])
        elif matches:
            await conn.execute(
                "UPDATE chat_messages SET scope_token=NULL WHERE id=ANY($1::bigint[])", matches
            )

    async def _dependents(self, conn, event_id):
        # Both older and current rows already seal their complete source
        # list. Stream it once, without a second copy or a per-item query.
        facts, summaries = [], []
        async for row in conn.cursor(
            "SELECT id, body_enc FROM facts WHERE status IN ('active','disputed')"
        ):
            body = self._cipher.decrypt_json(row["body_enc"], aad=f"facts:body_enc:{row['id']}")
            if event_id in body.get("provenance", []):
                facts.append(row["id"])
        async for row in conn.cursor("SELECT id, body_enc FROM summaries"):
            body = self._cipher.decrypt_json(row["body_enc"], aad=f"summaries:body_enc:{row['id']}")
            if event_id in body.get("source_event_ids", []):
                summaries.append(row["id"])
        return facts, summaries

    async def preview(self, kind, item_id):
        if kind != "event":
            return "This stops use of the selected item. Original sources are not deleted."
        async with self._pool.acquire() as conn, conn.transaction():
            facts, summaries = await self._dependents(conn, item_id)
            count = await conn.fetchval(
                "SELECT count(*) FROM commitments WHERE source_event_id=$1 AND status='open'",
                item_id,
            )
        return f"This removes the item and its search entries. Affected claims: {len(facts)}. Summaries: {len(summaries)}. Open promises: {count}."

    async def _audit_forget(self, kind: str, item_id: int, actor: str, outcome: str) -> None:
        try:
            await self._audit.append(
                actor=actor,
                tool_name="memory.forget",
                decision="allow",
                params={"kind": kind, "id": item_id},
                outcome=outcome,
            )
        except Exception:
            log.warning("could not audit a forget", exc_info=True)
