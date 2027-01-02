"""Decision traces — the encrypted "why" behind every action.

The audit log is the *what*: append-only, hash-chained, parameters kept
as digests so the chain proves what was decided without storing what was
in the call. A trace is the *why*: what triggered the act, what the model
saw and said, how the authorization gate ruled each proposed call, and
what came back. Together they answer "why did you do that?" with a record
instead of a reconstruction.

One row per act, four kinds:
- turn      — one LLM turn: the trigger (messages, observations), every
              gated call with its ruling, the model's own words between
              calls, and its reply
- alert     — one alert fire: the stored condition, the matching event,
              the call it ran (the legacy kind `routine` still reads)
- scheduled — one scheduled action firing: the label, the call, the result
- carry_out — an approved call running: the approval, the result

Traces are encrypted at rest like all human-readable content, and they
are bookkeeping, not decisions: writing one must never break the act it
records, so the loop wraps every trace write in its own try/except.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from ..memory.crypto import Cipher
from ..memory.storage import guard_write
from ..message_catalog import render
from ..scope import require_access
from ..tools.result import STATUSES, is_queued

log = logging.getLogger("aether.agent.traces")

# what a trace row can be
TURN = "turn"
ALERT = "alert"
ROUTINE = "routine"  # legacy rows only; new fires use ALERT
SCHEDULED = "scheduled"
CARRY_OUT = "carry_out"


def _aad(trace_id: int) -> str:
    return f"decision_traces:trace_enc:{trace_id}"


@dataclass
class Trace:
    id: int
    kind: str
    label: str
    payload: dict[str, Any]  # decrypted
    created_at: datetime


class Traces:
    """Database-backed store for decision traces."""

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher) -> None:
        self._pool = pool
        self._cipher = cipher
        # a row written under an older content key is unreadable forever;
        # warning on every panel read would flood the log, so each bad id
        # gets one line per process
        self._warned: set[int] = set()

    async def create(self, *, kind: str, label: str = "", payload: dict[str, Any]) -> Trace:
        """Persist one trace — the same two-step encrypt pattern as every
        store: insert a placeholder, then write ciphertext bound to the
        row id via AAD, in the same transaction."""
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            row = await conn.fetchrow(
                "INSERT INTO decision_traces (kind, trace_enc, key_version)"
                " VALUES ($1, $2, $3) RETURNING id, created_at",
                kind,
                b"",  # placeholder until the id exists; replaced below, same transaction
                self._cipher.key_id,
            )
            trace_id = row["id"]
            await conn.execute(
                "UPDATE decision_traces SET trace_enc = $1, label_enc = $2 WHERE id = $3",
                self._cipher.encrypt_json(payload, aad=_aad(trace_id)),
                self._cipher.encrypt_text(label, aad=f"decision_traces:label_enc:{trace_id}"),
                trace_id,
            )
        return Trace(
            id=trace_id,
            kind=kind,
            label=label,
            payload=dict(payload),
            created_at=row["created_at"],
        )

    async def get(self, trace_id: int) -> Trace | None:
        row = await self._pool.fetchrow(
            "SELECT id, kind, label_enc, trace_enc, created_at FROM decision_traces WHERE id = $1",
            trace_id,
        )
        return self._to_trace(row) if row else None

    async def archive(self):
        """Stream encrypted decisions in pages for targeted owner lookups."""
        before = 2**63 - 1
        while True:
            await require_access()
            rows = await self._pool.fetch(
                "SELECT id, kind, label_enc, trace_enc, created_at FROM decision_traces"
                " WHERE id < $1 ORDER BY id DESC LIMIT 64",
                before,
            )
            if not rows:
                return
            before = rows[-1]["id"]
            for row in rows:
                yield self._to_trace(row)

    async def recent(self, limit: int = 20) -> list[Trace]:
        """Newest first — the explain tool's and the web panel's view."""
        rows = await self._pool.fetch(
            "SELECT id, kind, label_enc, trace_enc, created_at FROM decision_traces"
            " ORDER BY id DESC LIMIT $1",
            limit,
        )
        return [self._to_trace(r) for r in rows]

    async def recent_summaries(self, limit: int = 30, offset: int = 0) -> list[Trace]:
        """Newest first, header only — the panel list never needs the payload.

        Decrypting every trace body to render a one-line label was most of
        the trace list's cost. The detail route still reads the full row.
        """
        rows = await self._pool.fetch(
            "SELECT id, kind, label_enc, created_at FROM decision_traces"
            " ORDER BY id DESC LIMIT $1 OFFSET $2",
            limit,
            max(0, offset),
        )
        return [
            Trace(
                id=row["id"],
                kind=row["kind"],
                label=self._label(row),
                payload={},
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def _label(self, row: asyncpg.Record) -> str:
        blob = row.get("label_enc")
        if blob:
            try:
                return self._cipher.decrypt_text(blob, aad=f"decision_traces:label_enc:{row['id']}")
            except Exception:
                if row["id"] not in self._warned:
                    self._warned.add(row["id"])
                    log.warning("trace %s label undecryptable — treated as empty", row["id"])
        return ""

    def _to_trace(self, row: asyncpg.Record) -> Trace:
        trace_id = row["id"]
        try:
            payload = self._cipher.decrypt_json(row["trace_enc"], aad=_aad(trace_id))
        except Exception:
            if trace_id not in self._warned:
                self._warned.add(trace_id)
                log.warning("trace %s undecryptable — treated as empty", trace_id)
            payload = {}
        return Trace(
            id=trace_id,
            kind=row["kind"],
            label=self._label(row),
            payload=payload,
            created_at=row["created_at"],
        )


def _refusal_label(row: dict) -> str | None:
    """Never expose a raw field path, argument or service message in the panel."""
    error = row.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    data = row.get("data")
    field = data.get("field") if isinstance(data, dict) else None
    if code in ("not_loaded", "unknown_tool", "capacity"):
        return f"trace.{code}"
    if row.get("name") == "tools__load":
        return "trace.load_name" if field else "trace.load_failed"
    if row.get("decision") != "error":
        return None
    if code == "unexpected":
        return "trace.unexpected"
    if field in ("summary", "start", "end", "time_zone", "attendees", "to", "subject", "query"):
        return f"trace.{field}"
    if code in ("missing", "type"):
        return f"trace.{code}"
    return "trace.invalid" if field else "trace.check_failed"


def panel_payload(payload: dict, locale: str) -> dict:
    """Project only display fields. Old and current sealed rows stay untouched."""
    from .tools import describe_call, whatsapp_action, whatsapp_result, with_plain_calls

    def pick(row, *keys):
        return {k: row[k] for k in keys if k in row}

    def outcome(row):
        status = row.get("status")
        if status not in STATUSES:
            status = (
                "error"
                if row.get("is_error")
                else "ok"
                if row.get("is_error") is False and row.get("result")
                else "unknown"
            )
        if is_queued(row):
            return {"result": render("results.queued", locale=locale), "is_error": False}
        if whatsapp_action(row.get("tool") or row.get("name")) and (label := whatsapp_result(row)):
            return {"result": label, "is_error": status != "ok", "plain_result": True}
        if status == "refused" and row.get("decision") in ("error", "allow"):
            reason = _refusal_label(row)
            if reason:
                return {
                    "result": render(reason, locale=locale),
                    "is_error": True,
                    "plain_result": True,
                }
        group = "results" if status in ("partial", "uncertain", "pending") else "trace"
        return {
            "result": render(f"{group}.{status}", locale=locale),
            "is_error": row.get("is_error", False),
        }

    p = with_plain_calls(payload)
    view = pick(p, "approval_id", "decided_by", "sources")
    if p.get("reply") and p.get("chat_refs") and not p.get("reply_blocked"):
        view["reply"] = p["reply"]
    if "trigger" in p:
        trigger = p["trigger"] or {}
        view["trigger"] = {
            "messages": [
                pick(m, "surface", "handle", "text") for m in trigger.get("messages") or []
            ],
            "observations": [pick(o, "source", "kind") for o in trigger.get("observations") or []],
        }
    for key, fields in {
        "event": ("source", "kind"),
        "alert": ("title",),
        "routine": ("label",),
        "action": ("label", "run_at"),
    }.items():
        if p.get(key):
            view[key] = pick(p[key], *fields)
    view["calls"] = [
        {**pick(c, "plain", "decision", "approval_id"), **outcome(c)}
        for c in p.get("calls") or []
        if isinstance(c, dict)
    ]
    if p.get("tool"):
        view["plain"] = describe_call(p["tool"])
        view["params"] = pick(p.get("params") or {}, "to", "subject")
    if not view["calls"] and ("result" in p or "status" in p):
        view.update(outcome(p))
    if p.get("error") and not view.get("plain_result"):
        view["error"] = render(
            "trace.no_reply" if p["error"] == "empty model reply" else "trace.error", locale=locale
        )
    return view
