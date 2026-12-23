"""Structured views over the resident index.

Filtering and sorting cannot run in SQL once the values are sealed, so the
views every "what's urgent?", "what's due?" and "everything with X" question
reads from are built in process memory over `MemoryIndex`:

  - `pending_attention` orders the hot events the way the attention route
    needs them — urgency first, then the soonest deadline, then recency.
  - `commitments_view` is the open set ordered by due time.
  - `entity_timeline` is the person route's "everything with X".

These are substrate: with `memory.enrichment` off nothing ever carries a
urgency or a deadline, so the attention view reads empty rather than
guessing. A query router is what turns a question into one of these calls;
this module only answers them. `wants_attention` is the deterministic half
of that route — the keyword trigger — so a turn can already surface the view
it has.
"""

from __future__ import annotations

import contextlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg

from ..scope import in_model_context, visible_event
from .commitments import Commitment, Commitments
from .crypto import Cipher
from .indexes import IndexedEvent, MemoryIndex

log = logging.getLogger("aether.memory.views")

# facts always in the brief, in this order, before the ranked rest: a
# standing rule shapes every answer, and an identity fact is who the user is
_ALWAYS_FACT_TYPES = frozenset({"rule"})


def _word_set(text: str) -> set[str]:
    from .lexical import tokenize

    try:
        return set(tokenize(text or ""))
    except Exception:
        return set((text or "").lower().split())


# The words the attention route uses as its trigger ("kuch urgent hai?",
# "what's pending", "due today"). Cheap and deterministic: the route is a
# lookup, not a model call, and a false positive costs one view read.
_ATTENTION_TERMS = (
    "urgent",
    "asap",
    "pending",
    "deadline",
    "overdue",
    "attention",
    "due today",
    "due tomorrow",
    "needs reply",
    "waiting on",
    "follow up",
    "follow-up",
    "action required",
    "serious",
    "important",
)
_ATTENTION_RE = re.compile(
    "|".join(rf"\b{re.escape(term)}\b" for term in _ATTENTION_TERMS), re.IGNORECASE
)


def wants_attention(text: str) -> bool:
    """True when the words themselves ask for the attention view."""
    return bool(_ATTENTION_RE.search(text or ""))


@dataclass(frozen=True)
class AttentionItem:
    """One event the attention view kept, with the fields it renders."""

    event_id: int
    source: str
    kind: str
    occurred_at: datetime
    urgency: int
    deadline_at: datetime | None
    summary: str


def _zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


class Views:
    """The structured reads over the resident event index."""

    def __init__(
        self,
        index: MemoryIndex,
        commitments: Commitments | None = None,
        *,
        facts: Any = None,
        pool: asyncpg.Pool | None = None,
        cipher: Cipher | None = None,
        timezone: str = "Asia/Kolkata",
        cold_batch: int = 500,
        core_facts_chars: int = 1_500,
    ) -> None:
        self._index = index
        self._commitments = commitments
        self._facts = facts
        self._pool = pool
        self._cipher = cipher
        self._timezone = timezone
        self._cold_batch = cold_batch
        self._core_facts_chars = max(200, int(core_facts_chars))

    # -- attention ----------------------------------------------------------

    def pending_attention(
        self, *, now: datetime | None = None, limit: int = 20, min_urgency: int = 1
    ) -> list[AttentionItem]:
        """Urgent and due events, ordered urgency desc, deadline asc, recency.

        An undated event sorts behind every dated one at the same urgency —
        "no deadline" is not "due now" — and noise never enters. The set is
        the resident hot set: a question about a very old event cold-scans
        through `entity_timeline`/`ensure_since` instead.
        """
        now = now or datetime.now(UTC)
        items: list[AttentionItem] = []
        for event in self._index.all_events():
            if (
                (in_model_context() and not visible_event(event))
                or event.noise
                or event.urgency < min_urgency
            ):
                continue
            items.append(
                AttentionItem(
                    event_id=event.id,
                    source=event.source,
                    kind=event.kind,
                    occurred_at=event.occurred_at,
                    urgency=event.urgency,
                    deadline_at=event.deadline_at,
                    summary=event.summary,
                )
            )
        items.sort(
            key=lambda item: (
                -item.urgency,
                item.deadline_at is None,
                item.deadline_at or now,
                -item.occurred_at.timestamp(),
            )
        )
        return items[:limit]

    def render_attention(
        self, items: list[AttentionItem], *, now: datetime | None = None, limit: int = 5
    ) -> str:
        """Plain lines for the attention block, deadline rendered in the
        user's timezone and marked overdue once it has passed."""
        now = now or datetime.now(UTC)
        zone = _zone(self._timezone)
        lines: list[str] = []
        for item in items[:limit]:
            parts = [f"urgent({item.urgency})" if item.urgency >= 2 else "noted"]
            if item.deadline_at is not None:
                due = item.deadline_at.astimezone(zone)
                stamp = due.strftime("%Y-%m-%d %H:%M")
                parts.append(f"overdue since {stamp}" if due < now else f"due {stamp}")
            who = f"{item.source}/{item.kind}"
            summary = item.summary or "(no summary)"
            lines.append(f"- {', '.join(parts)}: {who} — {summary}")
        return "\n".join(lines)

    # -- commitments --------------------------------------------------------

    async def commitments_view(self, limit: int = 50) -> list[Commitment]:
        """The open commitments, soonest due first.

        The due time is sealed, so the ordering happens inside the store
        after the bounded open-set read — Postgres is never asked to sort a
        column it cannot read.
        """
        if self._commitments is None:
            return []
        return [
            item
            for item in await self._commitments.list_open(limit=limit)
            if not item.source_event_id or self._index.visible_sources([item.source_event_id])
        ]

    async def priorities(
        self, *, now: datetime, limit: int = 6, require_source: bool = False
    ) -> list[Commitment]:
        """Rank after visibility and decryption, not by the newest row IDs.

        Keep a place for a reply someone else owes, even on a busy day.
        """
        if limit <= 0:
            return []
        items = await self.commitments_view(limit=50)
        zone = _zone(self._timezone)
        today = now.astimezone(zone).date()

        def rank(item):
            due = item.due_at
            if due and due < now:
                group = 0
            elif due and due.astimezone(zone).date() == today:
                group = 1
            elif item.urgency >= 2:
                group = 2
            else:
                group = 3
            return group, due is None, due or now, -item.urgency, -item.created_at.timestamp()

        if require_source:
            items = [item for item in items if item.source_event_id]
        ordered = sorted(items, key=rank)
        mine = [item for item in ordered if item.kind != "awaiting_reply"]
        waiting = [item for item in ordered if item.kind == "awaiting_reply"]
        take = min(len(mine), max(0, limit - int(bool(waiting) and limit > 1)))
        return mine[:take] + waiting[: limit - take]

    async def waiting_review(
        self, *, connected: list[str], now: datetime | None = None
    ) -> tuple[str, int] | None:
        """One generic check-in for the two-day cohort, never a claim of no reply."""
        local = (now or datetime.now(UTC)).astimezone(_zone(self._timezone))
        if local.hour < 9 or not connected:
            return None
        for item in await self.priorities(now=local, require_source=True):
            if item.kind != "awaiting_reply" or item.due_at:
                continue
            if (local.date() - item.created_at.astimezone(local.tzinfo).date()).days != 2:
                continue
            event = self._index.get(item.source_event_id)
            if (
                event
                and event.source in connected
                and not event.noise
                and not event.meta.get("imported")
                and not event.meta.get("scope")
                and visible_event(event)
            ):
                return local.date().isoformat(), event.id
        return None

    def render_commitments(
        self, items: list[Commitment], *, now: datetime | None = None, limit: int = 5
    ) -> str:
        """Plain lines for the open commitments, overdue marked in the
        user's timezone."""
        now = now or datetime.now(UTC)
        zone = _zone(self._timezone)
        lines: list[str] = []
        for commitment in items[:limit]:
            when = ""
            if commitment.due_at is not None:
                due = commitment.due_at.astimezone(zone)
                stamp = due.strftime("%Y-%m-%d %H:%M")
                when = f" — overdue since {stamp}" if due < now else f" — due {stamp}"
            lines.append(f"- {commitment.kind}: {commitment.text}{when}")
        return "\n".join(lines)

    # -- core facts ---------------------------------------------------------

    async def core_facts(
        self,
        text: str,
        *,
        entity_ids: tuple[int, ...] = (),
        now: datetime | None = None,
        limit_chars: int | None = None,
    ) -> str:
        """The always-on facts block as one rendered string."""
        items = await self.core_fact_items(
            text, entity_ids=entity_ids, now=now, limit_chars=limit_chars
        )
        return "\n".join(_fact_line(fact) for fact in items)

    async def core_fact_items(
        self,
        text: str,
        *,
        entity_ids: tuple[int, ...] = (),
        now: datetime | None = None,
        limit_chars: int | None = None,
    ) -> list[Any]:
        """The facts the brief keeps: standing rules first, then the claims
        most relevant to this question, inside a character budget.
        """
        if self._facts is None:
            return []
        now = now or datetime.now(UTC)
        try:
            facts = await self._facts.active(now=now)
        except Exception:
            log.warning("could not read active facts for the brief", exc_info=True)
            return []
        # The legacy trusted bit also covered arbitrary documents. Only
        # explicit assertions belong in the owner brief; outside information
        # is still available through its scoped source, not as instructions.
        facts = [
            fact
            for fact in facts
            if (not in_model_context() or fact.origin == "statement")
            and self._index.visible_sources(fact.provenance)
        ]
        if not facts:
            return []
        wanted = set(entity_ids)
        query_words = _word_set(text)

        def rank(fact: Any) -> tuple[int, float]:
            always = 1 if fact.type in _ALWAYS_FACT_TYPES else 0
            words = _word_set(f"{fact.key} {fact.value} {fact.subject}")
            overlap = len(words & query_words) / max(1, len(words))
            entity = 1.0 if fact.subject_identity_id in wanted else 0.0
            age_days = max(0.0, (now - fact.created_at).total_seconds() / 86_400)
            recency = 1.0 / (1.0 + age_days / 30.0)
            return (always, overlap + 0.5 * entity + 0.1 * recency + 0.1 * fact.confidence)

        ordered = sorted(facts, key=rank, reverse=True)
        budget = self._core_facts_chars if limit_chars is None else max(200, int(limit_chars))
        kept: list[Any] = []
        used = 0
        for fact in ordered:
            line = _fact_line(fact)
            if used + len(line) > budget:
                continue
            kept.append(fact)
            used += len(line) + 1
        return kept

    # -- entity timeline ----------------------------------------------------

    async def entity_timeline(
        self, entity_id: int, *, since: datetime | None = None, limit: int = 50
    ) -> list[IndexedEvent]:
        """Every event that references one identity, newest first.

        The `by_entity` map answers from the hot set; a `since` older than
        what the index covers cold-scans in bounded batches until the window
        is complete, never the whole table for one question.
        """
        if since is not None and self._pool is not None and self._cipher is not None:
            with contextlib.suppress(Exception):
                # a cold scan that fails still answers from the hot set
                await self._index.ensure_since(
                    self._pool, self._cipher, since, batch=self._cold_batch
                )
        found = [
            e
            for e in self._index.events_for_entity(entity_id)
            if not in_model_context() or visible_event(e)
        ]
        if since is not None:
            found = [event for event in found if event.occurred_at >= since]
        return found[:limit]

    # -- provenance ---------------------------------------------------------

    def attention_payload(
        self, items: list[AttentionItem], *, now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """The attention view in the trace shape the panel already renders."""
        now = now or datetime.now(UTC)
        return [
            {
                "id": item.event_id,
                "source": item.source,
                "kind": item.kind,
                "urgency": item.urgency,
                "deadline_at": item.deadline_at.isoformat() if item.deadline_at else "",
                "summary": item.summary,
                "overdue": bool(item.deadline_at and item.deadline_at < now),
            }
            for item in items
        ]


def _fact_line(fact: Any) -> str:
    """One claim as the model reads it: whose it is, its key, its value."""
    who = (fact.subject or "").strip()
    if not who and fact.subject_identity_id is not None:
        who = "the user"
    if fact.type == "rule":
        return f"- rule: {fact.value}"
    if who:
        return f"- {who} — {fact.key}: {fact.value}"
    return f"- {fact.key}: {fact.value}"
