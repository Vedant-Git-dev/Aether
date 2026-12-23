"""The skill contract — the background worker's plug-in shape.

A skill is deterministic code the worker runs in phases: it DETECTS
opportunities from memory and the profile, PLANS one task in a few
plain fields, RUNS it with the tools the policy allows, and
REVALIDATES before anything the user approved actually fires. Detection and initial planning are code. Preparation can delegate
investigation to the model behind a narrower provider read gate.

The phases gate tools in code, not in prompts. detect and plan receive
an executor that only accepts reads — the worker wraps it before
handing it over (see `proactive.worker.read_only`) — while run receives
the full executor, where the policy still parks anything outbound for
approval. A skill that tries to make a change while planning is refused
in plain words before the policy is even asked.

The preparation skill offers only permitted observations from the registry.
Its draft is a private result, not permission for a subsequent send.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from ..proactive.store import Opportunity, ProactiveTask
from ..proactive.worker import Executor as Executor
from ..proactive.worker import RunOutcome
from ..workbench.base import JobResult, JobSpec

# one job spec in, one result out — the routing ladder already walked
Runner = Callable[[JobSpec], Awaitable[JobResult]]
# one plain note out through the worker's interruption budget — the only
# send a skill may use, so it can never bypass quiet hours or the policy
Notify = Callable[[str], Awaitable[Any]]


class ProfileSource(Protocol):
    """The workspace slice the skills read — the confirmed profile."""

    async def profile(self) -> list[Any]: ...


class EventReader(Protocol):
    """The memory slice the skills read — memorable history, and one
    event by id for revalidation."""

    async def recent_memorable(self, limit: int = 50, hours: float | None = None) -> list[Any]: ...

    async def get(self, event_id: int) -> Any | None: ...

    async def open_promises(self, events: list[Any]) -> list[tuple[Any, int, str]]: ...


class Skill(Protocol):
    """Everything the worker orchestrates and the panel explains, in one
    shape. `declared_actions` and `description` are plain words for the
    cards shown before anything runs; `sensitivity` is the workbench
    vocabulary (SENSITIVE when the skill's work leaves Aether or the
    user's own surfaces), so a job a skill dispatches can inherit an
    honest class instead of failing safe."""

    name: str
    description: str
    declared_actions: tuple[str, ...]
    sensitivity: str

    async def detect(
        self, profile: ProfileSource | None, events: EventReader | None, executor: Executor | None
    ) -> list[Opportunity]: ...

    async def plan(
        self,
        opportunity: Opportunity,
        profile: ProfileSource | None,
        executor: Executor | None,
    ) -> dict[str, Any]: ...

    async def run(
        self,
        task: ProactiveTask,
        workbench: Runner | None,
        executor: Executor | None,
        notify: Notify | None = None,
    ) -> RunOutcome: ...

    async def revalidate(
        self, opportunity: Opportunity, profile: ProfileSource | None, events: EventReader | None
    ) -> bool: ...
