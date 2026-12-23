"""Explicit, local work only. Never discover drafts or call a provider."""

from ..proactive.worker import RunOutcome
from ..workbench.base import SENSITIVE


class DraftReviewSkill:
    name = "draft_review"
    description = "Check one selected draft against the owner's limits"
    declared_actions = ("Save the check result with the objective",)
    sensitivity = SENSITIVE

    async def detect(self, profile, events, executor):
        return []

    async def revalidate(self, opportunity, profile, events):
        return opportunity.skill == self.name and opportunity.detail.get("method") in (
            "required_text",
            "forbidden_text",
            "word_limit",
        )

    async def plan(self, opportunity, profile, executor):
        if not await self.revalidate(opportunity, profile, None):
            raise ValueError
        return {"method": opportunity.detail["method"]}

    async def run(self, task, workbench, executor, notify=None):
        # No I/O, executor, notification or workbench capability. The worker
        # verifies the measurement separately before it can advance the plan.
        draft = task.opportunity["draft"]
        method = task.plan["method"]
        if method == "word_limit":
            count = len(draft.split())
        elif method in ("required_text", "forbidden_text"):
            count = draft.count(task.opportunity["value"])
        else:
            return RunOutcome("", refused=True)
        return RunOutcome("", measurement=(task.opportunity_key, count))
