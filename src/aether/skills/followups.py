"""Suggest a private follow-up for a still-open, source-backed owner promise."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ..llm.types import ToolCall
from ..proactive.store import Opportunity, ProactiveTask
from ..proactive.worker import RunOutcome
from ..workbench.base import SENSITIVE
from .base import EventReader, Executor, Notify, ProfileSource, Runner

_REPLY_TOOLS = {"gmail": "gmail__send_email"}


class FollowupsSkill:
    name: str = "followups"
    description: str = "Remind you privately about open promises you made"
    declared_actions: tuple[str, ...] = ("send a reply", "send you a reminder")
    sensitivity: str = SENSITIVE  # its work can leave Aether, so it says so

    # The worker must not queue a suggestion for later based on old evidence.
    live_suggestion = True

    def __init__(
        self,
        connected: Callable[[], list[str]] | None = None,
        *,
        waiting: Callable[[], Awaitable[tuple[str, int] | None]] | None = None,
    ) -> None:
        self._connected = connected
        self._waiting = waiting

    async def _review(self) -> Opportunity | None:
        if self._waiting and (match := await self._waiting()):
            day, event_id = match
            return Opportunity(
                key=f"waiting:{day}",
                skill=self.name,
                label="Review replies you’re waiting for",
                score=4.0,
                detail={"event_id": event_id, "waiting_review": True},
            )
        return None

    async def _opportunities(self, events: EventReader, sources: list[Any]) -> list[Opportunity]:
        connected = set(self._connected()) if self._connected else None
        found = []
        for event, commitment_id, text in await events.open_promises(sources):
            if connected is not None and event.source not in connected:
                continue
            # Keep the original key for the first promise so a previously
            # claimed event cannot acquire a second notice after an upgrade.
            key = f"followup:{event.id}"
            if commitment_id != event.meta["promise_ids"][0]:
                key += f":{commitment_id}"
            found.append(
                Opportunity(
                    key=key,
                    skill=self.name,
                    label=f"follow up on: {text[:60]}",
                    score=5.0,
                    detail={
                        "event_id": event.id,
                        "commitment_id": commitment_id,
                        "promise": text,
                        "source": event.source,
                    },
                )
            )
        return found

    async def detect(
        self, profile: ProfileSource | None, events: EventReader | None, executor: Executor | None
    ) -> list[Opportunity]:
        if events is None:
            return []
        found = await self._opportunities(events, await events.recent_memorable(limit=50))
        if review := await self._review():
            found.append(review)
        return found

    async def plan(
        self,
        opportunity: Opportunity,
        profile: ProfileSource | None,
        executor: Executor | None,
    ) -> dict[str, Any]:
        text = str(opportunity.detail.get("promise", ""))
        if not opportunity.detail.get("address"):
            return {"step": "remind you privately"}
        return {
            "step": "draft the reply",
            "draft": f"Following up on what you mentioned — {text[:200]}",
        }

    async def run(
        self,
        task: ProactiveTask,
        workbench: Runner | None,
        executor: Executor | None,
        notify: Notify | None = None,
    ) -> RunOutcome:
        detail = task.opportunity
        if detail.get("waiting_review"):
            return RunOutcome(
                summary="You saved a waiting item two days ago. Open Tasks to check whether you still need a reply.",
                informational=True,
                suggestion_event=detail["event_id"],
            )
        text = str(detail.get("promise", ""))
        if not text:
            return RunOutcome(summary="This follow-up is no longer current.", failed=True)
        draft = f"Following up on what you mentioned — {text[:200]}"
        tool = _REPLY_TOOLS.get(str(detail.get("source", "")))
        if tool is not None and detail.get("address"):
            if executor is None:
                raise RuntimeError("the worker isn't wired to tools, so nothing could be sent")
            call = ToolCall(
                id=f"task-{task.id}",
                name=tool,
                arguments={
                    "to": str(detail["address"]),
                    "subject": "following up",
                    "body": draft,
                },
                plain="send the follow-up reply",
            )
            reply = await executor(call)
            if reply.status == "refused":
                return RunOutcome(summary=reply.content, refused=True)
            if reply.status == "pending" and isinstance(reply.pending_ref, int):
                return RunOutcome(
                    summary="I drafted the follow-up reply and it's waiting for your OK",
                    approval_id=reply.pending_ref,
                )
            if reply.status in ("partial", "uncertain"):
                return RunOutcome(
                    summary=reply.content, unresolved=reply.status, informational=True
                )
            if reply.status != "ok" or not reply.outcome.receipt:
                return RunOutcome(summary=reply.content, failed=True)
            return RunOutcome(summary="I sent the follow-up reply.", informational=True)
        return RunOutcome(
            summary=f"You said you’d do this: {text[:200]}",
            informational=True,
            suggestion_event=detail.get("event_id"),
        )

    async def revalidate(
        self, opportunity: Opportunity, profile: ProfileSource | None, events: EventReader | None
    ) -> bool:
        """Never trust a saved address or reuse a stale or unbound claim."""
        if opportunity.detail.get("waiting_review"):
            current = await self._review()
            return bool(
                current and current.key == opportunity.key and current.detail == opportunity.detail
            )
        if (
            events is None
            or not opportunity.detail.get("commitment_id")
            or not opportunity.detail.get("event_id")
        ):
            return False
        event = await events.get(int(opportunity.detail["event_id"]))
        if event is None:
            return False
        return any(
            candidate.key == opportunity.key and candidate.detail == opportunity.detail
            for candidate in await self._opportunities(events, [event])
        )
