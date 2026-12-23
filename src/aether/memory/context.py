"""Builds the agent's working context each turn.

Newest-first, bounded, LLM-free: recent memorable events, relationship
notes for the entities those events reference, and the pending-approval
queue. Today's contribution is capped by agent.daily_surface_cap so a
busy morning can't flood the prompt, and the whole thing is bounded by a
character budget before it ever reaches a prompt.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..authz.approvals import Approval, Approvals
from ..config import AgentConfig
from ..scope import visible_event, visible_record
from .entities import Entities, EntityNote, Sender
from .events import Event, EventStore, start_of_today

log = logging.getLogger("aether.memory.context")

# ~4000 tokens of context material at 4 chars/token, split across events
# and notes.
_CONTEXT_BUDGET_CHARS = 16_000


@dataclass
class AgentContext:
    events: list[Event] = field(default_factory=list)
    notes: list[EntityNote] = field(default_factory=list)
    pending_approvals: list[Approval] = field(default_factory=list)
    today_memorable: int = 0
    # one-off questions worth asking the user, on a solicited turn only —
    # currently the owner-alias confirmation
    questions: list[str] = field(default_factory=list)


def apply_daily_cap(events: list[Event], cap: int, now: datetime | None = None) -> list[Event]:
    """Keep at most `cap` of today's events, highest salience first; older
    history passes through untouched. Result stays newest-first."""
    now = now or datetime.now(UTC)
    today = [e for e in events if e.occurred_at.date() == now.date()]
    if len(today) <= cap:
        return events
    kept = {id(e) for e in sorted(today, key=lambda e: e.salience_score, reverse=True)[:cap]}
    combined = [e for e in events if e.occurred_at.date() != now.date() or id(e) in kept]
    combined.sort(key=lambda e: e.occurred_at, reverse=True)
    return combined


def bound_events(events: list[Event], budget_chars: int) -> list[Event]:
    """Take newest events until the character budget is spent."""
    used = 0
    out: list[Event] = []
    for event in events:
        size = len(json.dumps(event.payload, default=str))
        if used + size > budget_chars:
            break
        used += size
        out.append(event)
    return out


def collect_senders(events: list[Event]) -> list[Sender]:
    """Every sender referenced anywhere inside the events' payloads."""
    found: list[Sender] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            sender = obj.get("_sender")
            if isinstance(sender, dict) and sender.get("handle"):
                found.append(Sender(str(sender.get("platform", "")), str(sender["handle"])))
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    for event in events:
        walk(event.payload)
    return found


class ContextBuilder:
    def __init__(
        self,
        store: EventStore,
        entities: Entities,
        approvals: Approvals,
        config: AgentConfig,
        facts: Any = None,
    ) -> None:
        self._store = store
        self._entities = entities
        self._approvals = approvals
        self._config = config
        self._facts = facts

    async def build(
        self, *, with_questions: bool = False, include_recent: bool = True
    ) -> AgentContext:
        """Assemble the turn's working context.

        `with_questions` is set only when the user is actually present. An
        unprompted tick must never raise one of these — mail cannot prompt the
        user by itself, and this is a question, not an alert.
        """
        events = await self._store.recent_memorable(limit=50) if include_recent else []
        events = apply_daily_cap(
            [e for e in events if visible_event(e)], self._config.daily_surface_cap
        )
        events = bound_events(events, _CONTEXT_BUDGET_CHARS)

        notes: list[EntityNote] = []
        seen_identities: set[int] = set()
        for sender in collect_senders(events):
            entity = await self._entities.resolve_exact(sender.platform, sender.handle)
            if entity is None or entity.id in seen_identities:
                continue
            seen_identities.add(entity.id)
            notes.extend(await self._entities.notes_for(entity.id, limit=5))
        notes.sort(key=lambda n: n.created_at, reverse=True)
        notes = notes[:10]

        questions = await self._questions() if with_questions else []
        pending = [
            a for a in await self._approvals.list_pending() if visible_record(a.review or {})
        ]
        today_memorable = (
            await self._store.count_memorable_since(start_of_today()) if include_recent else 0
        )

        return AgentContext(
            events=events,
            notes=notes,
            pending_approvals=pending,
            today_memorable=today_memorable,
            questions=questions,
        )

    async def _questions(self) -> list[str]:
        """The one-off questions still waiting on an answer.

        Currently the owner-alias confirmation and a disputed fact's one
        check. Reading them is failure-tolerant: a question that cannot be
        loaded costs the turn its question, never the turn.
        """
        questions: list[str] = []
        try:
            pending = await self._entities.pending_alias_questions()
        except Exception:
            log.warning("could not read the pending alias questions", exc_info=True)
            pending = []
        questions.extend(alias_question_text(note.payload) for note in pending)
        questions.extend(await self._fact_questions())
        return questions

    async def _fact_questions(self) -> list[str]:
        """Ask once about each disputed fact. The asked marker is written
        only once the question is actually going into the turn."""
        if self._facts is None:
            return []
        try:
            disputed = await self._facts.pending_questions(limit=2)
        except Exception:
            log.warning("could not read the disputed facts", exc_info=True)
            return []
        if disputed and isinstance(self._store, EventStore):
            # Never put the words of an outside claim into a model instruction.
            disputed = [
                fact
                for fact in disputed
                if fact.origin == "statement" and self._store.visible_sources(fact.provenance)
            ]
        if not disputed:
            return []
        questions = [self._facts.question_text(fact) for fact in disputed]
        try:
            await self._facts.mark_asked([fact.id for fact in disputed])
        except Exception:
            log.warning("could not record a disputed fact question as asked", exc_info=True)
        return questions


def alias_question_text(payload: dict[str, Any]) -> str:
    """One pending alias question, in the words the model should use.

    It names the address and asks the one thing that is unknown, and it
    says how to answer — the reply is recorded through the existing
    note_entity tool, so this needs no tool of its own.
    """
    address = str(payload.get("address") or "an address")
    name = str(payload.get("name") or "").strip()
    who = f'"{name} <{address}>"' if name else f"{address}"
    return (
        f"ask once, in your own words, whether {who} is one of the user's own "
        "addresses — they are not in your records yet and the name matches them. "
        "If they confirm, call note_entity for that address with "
        'kind="owner_alias"; if they say no, do not ask again.'
    )
