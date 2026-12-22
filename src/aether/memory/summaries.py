"""Thread, daily and weekly summaries — the broad-question layer.

A summary is one sealed row per (kind, period): what happened in a mail
thread, in a day, or in a week. It feeds the brief and stands as a retrieval
candidate for broad questions ("what happened yesterday") that token search
alone answers poorly.

The row keeps a kind word and a keyed blind token over the period in
plaintext; the text and the source event ids are sealed and bound to the row.
The store upserts in place, so refreshing a thread after N new messages is one
statement that never piles up duplicates.

Optional model generation rides `memory.summaries`, off by default. The
summarizer is given the already-rendered event lines and returns plain text;
its failure costs the summary, never the turn.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import asyncpg

from ..llm.types import Message
from ..scope import owner_source
from .access import at_revision, revision
from .crypto import Cipher
from .storage import guard_write

log = logging.getLogger("aether.memory.summaries")

THREAD = "thread"
DAILY = "daily"
WEEKLY = "weekly"
KINDS = (THREAD, DAILY, WEEKLY)

MAX_SUMMARY_CHARS = 1_200


def _aad(summary_id: int) -> str:
    return f"summaries:body_enc:{summary_id}"


@dataclass(frozen=True)
class Summary:
    id: int
    kind: str
    period: str
    text: str
    source_event_ids: tuple[int, ...]
    as_of: datetime
    created_at: datetime


class Summarizer(Protocol):
    async def summarize(self, kind: str, period: str, items: list[str]) -> str:
        """One plain-text summary of the given rendered lines."""


class LLMSummarizer:
    """Adapts any `llm.Provider` into the summarizer: one short turn, plain
    text, no tools."""

    PROMPT = (
        "You write one short summary of the events below for a personal "
        "assistant's memory. Lead with what changed or needs attention; keep "
        "names and absolute dates; write plain prose, no headings, no bullet "
        "lists, no JSON, at most a short paragraph. Never invent anything not "
        "in the events."
    )

    def __init__(self, provider: Any) -> None:
        self._provider = provider

    async def summarize(self, kind: str, period: str, items: list[str]) -> str:
        if self._provider is None or not items:
            return ""
        text = "\n".join(f"- {item}" for item in items if item)
        if kind == THREAD:
            period = "recent messages"  # remote routing identifiers stay local
        turn = await self._provider.complete(
            self.PROMPT, [Message.user(f"({kind} {period})\n{text}")], tools=[]
        )
        return " ".join((turn.text or "").split())[:MAX_SUMMARY_CHARS]


class Summaries:
    """The sealed store of thread, daily and weekly summaries."""

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher) -> None:
        self._pool = pool
        self._cipher = cipher

    def _token(self, kind: str, period: str) -> bytes:
        return self._cipher.blind_token("summary_period", f"{kind}\x1f{period}")

    def markers(self, kind, period):
        return self._cipher.dedup_tags(f"summary-period\x00{kind}\x00{period}".encode())

    async def suppressed(self, kind, period, conn=None):
        return bool(
            await (conn or self._pool).fetchval(
                "SELECT 1 FROM forgotten_events WHERE dedup_mac=ANY($1::bytea[])",
                self.markers(kind, period),
            )
        )

    async def upsert(
        self,
        kind: str,
        period: str,
        text: str,
        source_event_ids: list[int] | tuple[int, ...] = (),
        *,
        now: datetime | None = None,
        expected: datetime | None = None,
        refresh: bool = False,
    ) -> Summary | None:
        """Write one summary, replacing the row for the same (kind, period).
        An empty text is a bug upstream, not a row."""
        clean = " ".join((text or "").split())[:MAX_SUMMARY_CHARS]
        if kind not in KINDS or not period or not clean:
            return None
        now = now or datetime.now(UTC)
        body = {
            "text": clean,
            "source_event_ids": [int(event_id) for event_id in source_event_ids],
            "as_of": now.isoformat(),
            "period": period,
        }
        token = self._token(kind, period)
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            if await self.suppressed(kind, period, conn):
                return None
            row = await conn.fetchrow(
                "INSERT INTO summaries (kind, period_token, body_enc, key_version, created_at)"
                " VALUES ($1, $2, $3, $4, now())"
                " ON CONFLICT (kind, period_token) DO UPDATE SET"
                " body_enc = EXCLUDED.body_enc, key_version = EXCLUDED.key_version,"
                " created_at = now()"
                " WHERE NOT $5::boolean OR summaries.created_at=$6"
                " RETURNING id, created_at",
                kind,
                token,
                b"",  # placeholder until the id exists; replaced below, same transaction
                self._cipher.key_id,
                refresh,
                expected,
            )
            if not row:
                return None
            summary_id = row["id"]
            await conn.execute(
                "UPDATE summaries SET body_enc = $1 WHERE id = $2",
                self._cipher.encrypt_json(body, aad=_aad(summary_id)),
                summary_id,
            )
        return Summary(
            id=summary_id,
            kind=kind,
            period=period,
            text=clean,
            source_event_ids=tuple(body["source_event_ids"]),
            as_of=now,
            created_at=row["created_at"],
        )

    async def blocked(self, kind, periods):
        markers = {tag: period for period in periods for tag in self.markers(kind, period)}
        if not markers:
            return set()
        rows = await self._pool.fetch(
            "SELECT dedup_mac FROM forgotten_events WHERE dedup_mac=ANY($1::bytea[])", list(markers)
        )
        return {markers[row["dedup_mac"]] for row in rows}

    async def prune_threads(self, cursor):
        """Bound recovery of orphaned digests; normal forgetting is transactional."""
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            rows = await conn.fetch(
                "SELECT id,kind,body_enc,created_at FROM summaries WHERE kind=$1 AND id>$2 ORDER BY id LIMIT 16 FOR UPDATE",
                THREAD,
                cursor,
            )
            if not rows:
                return 0
            summaries = [summary for row in rows if (summary := self._to_summary(row))]
            ids = {i for summary in summaries for i in summary.source_event_ids}
            present = {
                row["id"]
                for row in await conn.fetch(
                    "SELECT id FROM events WHERE id=ANY($1::bigint[]) AND NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE event_id=events.id)",
                    list(ids),
                )
            }
            stale = [
                summary.id
                for summary in summaries
                if not present.issuperset(summary.source_event_ids)
            ]
            if stale:
                await conn.execute("DELETE FROM summaries WHERE id=ANY($1::bigint[])", stale)
            return rows[-1]["id"]

    async def existing(self, kind, periods):
        tokens = [self._token(kind, period) for period in periods]
        if not tokens:
            return {}
        rows = await self._pool.fetch(
            "SELECT id, kind, period_token, body_enc, created_at FROM summaries"
            " WHERE kind=$1 AND period_token=ANY($2::bytea[])",
            kind,
            tokens,
        )
        return {item.period: item for row in rows if (item := self._to_summary(row))}

    async def get(self, kind: str, period: str) -> Summary | None:
        row = await self._pool.fetchrow(
            "SELECT id, kind, period_token, body_enc, created_at FROM summaries"
            " WHERE kind = $1 AND period_token = $2",
            kind,
            self._token(kind, period),
        )
        return self._to_summary(row) if row else None

    async def by_id(self, summary_id: int) -> Summary | None:
        row = await self._pool.fetchrow(
            "SELECT id, kind, period_token, body_enc, created_at FROM summaries WHERE id = $1",
            summary_id,
        )
        return self._to_summary(row) if row else None

    async def delete(self, summary_id: int) -> bool:
        """Remove one saved synthesis. The raw events it described stay; only
        the derived summary goes."""
        result = await self._pool.execute("DELETE FROM summaries WHERE id = $1", summary_id)
        return result.endswith(" 1")

    async def recent(self, kind: str, limit: int = 5) -> list[Summary]:
        """The newest summaries of one kind — the read the brief and broad
        retrieval use. Ordering happens in memory: `created_at` is
        bookkeeping, but the period inside the body is not, so Postgres
        cannot sort by it."""
        rows = await self._pool.fetch(
            "SELECT id, kind, period_token, body_enc, created_at FROM summaries"
            " WHERE kind = $1 ORDER BY created_at DESC LIMIT $2",
            kind,
            limit,
        )
        found = [summary for row in rows if (summary := self._to_summary(row)) is not None]
        return found

    def _to_summary(self, row: asyncpg.Record) -> Summary | None:
        summary_id = int(row["id"])
        try:
            body = self._cipher.decrypt_json(row["body_enc"], aad=_aad(summary_id))
        except Exception:
            log.warning("summary %s body undecryptable — skipped", summary_id)
            return None
        if not isinstance(body, dict):
            return None
        return Summary(
            id=summary_id,
            kind=str(row["kind"]),
            period=str(body.get("period") or ""),
            text=str(body.get("text") or ""),
            source_event_ids=tuple(
                int(item) for item in (body.get("source_event_ids") or []) if _is_int(item)
            ),
            as_of=_optional_time(body.get("as_of")) or row["created_at"],
            created_at=row["created_at"],
        )


class SummaryJob:
    """Generate the summaries that are due, one per tick.

    Deterministic scheduling: a thread refreshes after N new messages, each
    past day gets one daily summary, and the previous ISO week gets one
    weekly summary. The model call is the summarizer's; this class only
    decides what is due and reads the events to feed it. One summary per
    tick keeps a backlog from becoming a burst of model calls.
    """

    MIN_LINES = 2
    MAX_LINES = 80

    def __init__(
        self,
        *,
        events: Any,
        summaries: Summaries,
        summarizer: Summarizer | None,
        memory: Any,
        timezone: str = "Asia/Kolkata",
        clock: Any = None,
        learning=False,
        counters=None,
    ) -> None:
        self._learning = learning
        self._cursor = 0
        self._next_cleanup = None
        self._counters = counters
        self._events = events
        self._summaries = summaries
        self._summarizer = summarizer
        self._memory = memory
        self._timezone = timezone
        self._clock = clock or (lambda: datetime.now(UTC))

    async def tick(self, now: datetime | None = None) -> int:
        """Write at most one due summary. Returns how many were written."""
        model = self._summarizer is not None and getattr(self._memory, "summaries", False)
        access = getattr(self._events, "access", None)
        if not model and not (access and self._learning):
            return 0
        rev = None
        learning = False
        if access:
            rev, preferences = await access.read()
            learning = bool(self._learning and rev and preferences.allows("learning"))
            if preferences.restricted or not learning and not model:
                return 0
        with at_revision(rev):
            now = now or self._clock()
            if learning and (not self._next_cleanup or self._next_cleanup <= now):
                self._cursor = await self._summaries.prune_threads(self._cursor)
                self._next_cleanup = now + timedelta(hours=1)
            return await self._write_due(now, model, access, learning)

    async def _write_due(self, now, model, access, learning):
        try:
            recent = [
                e
                for e in await self._events.recent(limit=400)
                if owner_source(e.source, e.kind) and not e.meta.get("scope")
            ]
        except Exception:
            log.warning("Could not read events for a summary.")
            return 0
        if not recent:
            return 0
        due = await self._thread_candidate(recent, learning)
        if not due and model:
            due = await self._daily_candidate(
                recent, now, learning
            ) or await self._weekly_candidate(recent, now, learning)
        if not due:
            return 0
        kind, period, items, ids, expected = due
        if access and (
            await self._summaries.suppressed(kind, period) or not await access.current(revision())
        ):
            return 0
        # A deterministic digest contains only complete, distinct original lines.
        # Never send an earlier synthesis back into the summarizer.
        text = ""
        if learning and kind == THREAD:
            text = "Recent changes: "
            for line in dict.fromkeys(reversed(items)):
                if len(text) + len(line) + 3 <= MAX_SUMMARY_CHARS:
                    text += line + " · "
            text = text.removesuffix(" · ")
        if model and (
            not access
            or self._counters
            and await self._counters.reserve(day_key(now, self._timezone), "summary_calls", 24)
        ):
            if access and not await access.current(revision()):
                return 0
            try:
                text = await self._summarizer.summarize(kind, period, items) or text
            except Exception:
                log.warning("Optional synthesis unavailable.")
        if not text:
            return 0
        written = await self._summaries.upsert(
            kind, period, text, ids, now=now, expected=expected, refresh=True
        )
        return int(written is not None)

    async def _thread_candidate(self, recent, learning):
        threshold = max(1, int(getattr(self._memory, "summary_thread_messages", 10)))
        groups = {}
        for event in recent:
            thread = _thread_of(event)
            if not thread or event.noise or (learning and not event.meta.get("thread_learning")):
                continue
            if getattr(self._events, "access", None):
                # Do not combine equal remote IDs from unrelated feeds.
                thread = json.dumps([event.source, event.meta.get("account"), thread])
            groups.setdefault(thread, {})[event.id] = event
        groups = {k: v for k, v in groups.items() if len(v) >= max(self.MIN_LINES, threshold)}
        existing = await self._summaries.existing(THREAD, groups)
        old_periods = {key: _thread_of(next(iter(group.values()))) for key, group in groups.items()}
        blocked = await self._summaries.blocked(THREAD, set(groups) | set(old_periods.values()))
        for thread, events in groups.items():
            if thread in blocked or old_periods[thread] in blocked:
                continue
            previous = existing.get(thread)
            watermark = max(previous.source_event_ids, default=0) if previous else 0
            ordered = [events[i] for i in sorted(events)]
            items, ids = _render_lines(ordered, original=learning)
            if len(ids) < self.MIN_LINES or sum(i > watermark for i in ids) < threshold:
                continue
            return (
                THREAD,
                thread,
                items[-self.MAX_LINES :],
                ids[-self.MAX_LINES :],
                previous.created_at if previous else None,
            )
        return None

    async def _daily_candidate(self, recent: list[Any], now: datetime, learning):
        groups: dict[str, list[Any]] = {}
        for event in recent:
            groups.setdefault(day_key(event.occurred_at, self._timezone), []).append(event)
        yesterday = day_key(now - timedelta(days=1), self._timezone)
        existing = await self._summaries.existing(DAILY, groups)
        blocked = await self._summaries.blocked(DAILY, groups)
        for day in sorted(groups, reverse=True):
            if day == day_key(now, self._timezone):
                continue  # today is still being written
            if day != yesterday and len(groups[day]) < 3:
                continue
            if day in existing or day in blocked:
                continue
            items, ids = _render_lines(groups[day], original=learning)
            if len(items) >= self.MIN_LINES:
                return DAILY, day, items[: self.MAX_LINES], ids[: self.MAX_LINES], None
        return None

    async def _weekly_candidate(self, recent: list[Any], now: datetime, learning):
        previous = week_key(now - timedelta(days=7), self._timezone)
        if await self._summaries.get(
            WEEKLY, previous
        ) is not None or await self._summaries.suppressed(WEEKLY, previous):
            return None
        events = [
            event for event in recent if week_key(event.occurred_at, self._timezone) == previous
        ]
        items, ids = _render_lines(events, original=learning)
        if len(items) < self.MIN_LINES:
            return None
        return WEEKLY, previous, items[: self.MAX_LINES], ids[: self.MAX_LINES], None


def _thread_of(event: Any) -> str:
    payload = getattr(event, "payload", None)
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("thread_id") or "").strip()


def _render_lines(events: list[Any], *, original=False) -> tuple[list[str], list[int]]:
    lines: list[str] = []
    ids: list[int] = []
    for event in events:
        if getattr(event, "noise", False):
            continue
        line = _event_line(event, original)
        if not line:
            continue
        lines.append(line)
        ids.append(int(event.id))
    return lines, ids


def _event_line(event: Any, original: bool) -> str:
    summary = str(getattr(event, "summary", "") or "").strip()
    payload = getattr(event, "payload", None)
    if not isinstance(payload, dict):
        return ""
    if not original and summary:
        return summary[:400]
    fields = (
        ("snippet", "text", "body", "caption", "subject", "filename")
        if original
        else ("subject", "snippet", "text", "caption", "filename")
    )
    for key in fields:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            if not original:
                return value.strip()[:200]
            if len(value.strip()) <= 400:
                return value.strip()
    return ""


def day_key(when: datetime, timezone: str = "Asia/Kolkata") -> str:
    """The daily summary's period key: the user's own calendar day."""
    from .timewindow import zone

    return when.astimezone(zone(timezone)).date().isoformat()


def week_key(when: datetime, timezone: str = "Asia/Kolkata") -> str:
    """The weekly summary's period key: ISO year-week in the user's zone."""
    from .timewindow import zone

    local = when.astimezone(zone(timezone))
    year, week, _ = local.isocalendar()
    return f"{year}-W{week:02d}"


def _optional_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _is_int(value: Any) -> bool:
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True
