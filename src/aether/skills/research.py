"""The research skill — a topic from your profile, looked up and kept.

Each confirmed profile entry names something you care about; once a
week the skill looks one up on the web and keeps the notes as a
workspace fact. The key carries the ISO week, so a topic can recur
without ever becoming two tasks in the same week — the dedup the store
enforces does the rest. The search and the note both run through the
executor's gate. The topic goes to the search provider; the note stays
in the workspace. Neither needs approval by default.
"""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from typing import Any

from ..llm.types import ToolCall
from ..proactive.store import Opportunity, ProactiveTask
from ..proactive.worker import RunOutcome
from ..workbench.base import ORDINARY
from .base import EventReader, Executor, Notify, ProfileSource, Runner


def _week(now: datetime | None = None) -> str:
    """The ISO week a research key is bucketed by — one look per topic
    per week, the only repeat the dedup allows."""
    iso = (now or datetime.now()).isocalendar()
    return f"{iso.year}-W{iso.week}"


def _topic_detail(topic: str) -> dict[str, str]:
    # Bind the sealed task to the whole entry without expanding the web query.
    detail = {"topic": topic[:200]}
    if topic != detail["topic"]:
        detail["version"] = sha256(topic.encode()).hexdigest()
    return detail


class ResearchSkill:
    name: str = "research"
    description: str = "Look up something you care about and keep the notes"
    declared_actions: tuple[str, ...] = ("save a note in your workspace",)
    sensitivity: str = ORDINARY  # reads the web, writes only to the workspace

    async def detect(
        self, profile: ProfileSource | None, events: EventReader | None, executor: Executor | None
    ) -> list[Opportunity]:
        if profile is None:
            return []
        found: list[Opportunity] = []
        for entry in await profile.profile():
            topic = str(getattr(entry, "text", "")).strip()
            if not topic:
                continue
            found.append(
                Opportunity(
                    key=f"research:{topic[:80].lower()}:{_week()}",
                    skill=self.name,
                    label=f"look up {topic[:60]}",
                    score=3.0,
                    detail=_topic_detail(topic),
                )
            )
        return found

    async def plan(
        self,
        opportunity: Opportunity,
        profile: ProfileSource | None,
        executor: Executor | None,
    ) -> dict[str, Any]:
        topic = str(opportunity.detail.get("topic", ""))
        return {"step": "search the web and keep the digest", "query": topic}

    async def run(
        self,
        task: ProactiveTask,
        workbench: Runner | None,
        executor: Executor | None,
        notify: Notify | None = None,
    ) -> RunOutcome:
        if executor is None:
            raise RuntimeError("the worker isn't wired to tools, so nothing could be looked up")
        topic = str(task.opportunity.get("topic", ""))
        results = await executor(
            ToolCall(
                id=f"task-{task.id}",
                name="web_search",
                arguments={"query": topic},
                plain="search the web",
            )
        )
        if results.status not in ("ok", "empty"):
            raise RuntimeError(results.content)
        if results.status == "empty":
            return RunOutcome(summary=f"I looked up {topic[:60]} and found nothing to keep")
        digest = f"Research notes on {topic} (looked up {datetime.now():%Y-%m-%d}):\n\n{results.content[:600]}"
        saved = await executor(
            ToolCall(
                id=f"task-{task.id}",
                name="workspace_remember",
                arguments={"text": digest, "kind": "fact", "category": "Research"},
                plain="keep the research note",
            )
        )
        if saved.status == "pending" and isinstance(saved.pending_ref, int):
            return RunOutcome(
                summary="The research note is waiting for approval.", approval_id=saved.pending_ref
            )
        if saved.status in ("partial", "uncertain"):
            return RunOutcome(summary=saved.content, unresolved=saved.status, informational=True)
        if saved.status != "ok" or not saved.outcome.receipt:
            raise RuntimeError(saved.content)
        return RunOutcome(summary=f"I looked up {topic[:60]} and kept the notes in your workspace")

    async def revalidate(
        self, opportunity: Opportunity, profile: ProfileSource | None, events: EventReader | None
    ) -> bool:
        """The topic still has to be part of the confirmed profile when an
        approval fires — a topic you took off your profile is not
        something to act on."""
        if profile is None:
            return False
        return any(
            _topic_detail(topic) == opportunity.detail
            for entry in await profile.profile()
            if (topic := str(getattr(entry, "text", "")).strip())
        )
