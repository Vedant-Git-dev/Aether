"""Turn first-person promises into a reply draft or a single private note."""

from __future__ import annotations

import re
from typing import Any

from ..llm.types import ToolCall
from ..memory.enrich import is_reminder_request
from ..proactive.store import Opportunity, ProactiveTask
from ..proactive.worker import RunOutcome
from ..workbench.base import SENSITIVE
from .base import DENIED, HELD, EventReader, Executor, Notify, ProfileSource, Runner, held_approval

_PROMISE = re.compile(r"\bi(?:['’]ll|\s+will)\s+(?!not\b)\w+", re.I)
_REPLY_TOOLS = {"gmail": "gmail__send_email"}


def _text_of(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("text", "body", "snippet", "caption"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


class FollowupsSkill:
    name: str = "followups"
    description: str = "Spot promises you made and draft the follow-up"
    declared_actions: tuple[str, ...] = ("send a reply", "send you a reminder")
    sensitivity: str = SENSITIVE  # its work can leave Aether, so it says so

    async def detect(
        self, profile: ProfileSource | None, events: EventReader | None, executor: Executor | None
    ) -> list[Opportunity]:
        if events is None:
            return []
        found: list[Opportunity] = []
        for event in await events.recent_memorable(limit=50):
            text = _text_of(getattr(event, "payload", None))
            if is_reminder_request(text) or not _PROMISE.search(text):
                continue
            payload = getattr(event, "payload", {}) or {}
            sender = payload.get("_sender") if isinstance(payload, dict) else None
            address = ""
            if isinstance(sender, dict):
                handle = str(sender.get("handle", ""))
                if "@" in handle:
                    address = handle
            found.append(
                Opportunity(
                    key=f"followup:{event.id}",
                    skill=self.name,
                    label=f"follow up on: {text[:60]}",
                    score=5.0,
                    detail={
                        "event_id": event.id,
                        "promise": text[:400],
                        "source": str(getattr(event, "source", "")),
                        "address": address,
                    },
                )
            )
        return found

    async def plan(
        self,
        opportunity: Opportunity,
        profile: ProfileSource | None,
        executor: Executor | None,
    ) -> dict[str, Any]:
        text = str(opportunity.detail.get("promise", ""))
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
        text = str(detail.get("promise", ""))
        if not text or is_reminder_request(text):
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
            if reply.startswith(DENIED):
                return RunOutcome(summary=reply, refused=True)
            if reply.startswith(HELD):
                # the staged action's id rides back so the task's own
                # Approve button carries exactly this one out (after
                # revalidation)
                return RunOutcome(
                    summary="I drafted the follow-up reply and it's waiting for your OK",
                    tokens=0,
                    approval_id=held_approval(reply),
                )
            return RunOutcome(summary="I sent the follow-up reply.", informational=True)
        return RunOutcome(summary=f"You said you’d do this: {text[:200]}", informational=True)

    async def revalidate(
        self, opportunity: Opportunity, profile: ProfileSource | None, events: EventReader | None
    ) -> bool:
        """The promise still has to be in memory when an approval fires —
        an event that vanished means the thread moved on without us."""
        if events is None:
            return False
        event = await events.get(int(opportunity.detail.get("event_id", 0)))
        return event is not None
