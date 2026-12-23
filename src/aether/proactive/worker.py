"""The proactive worker — the background loop that looks for work while
the user is away, in the SchedulerWorker shape (start/stop asyncio task,
boot re-arm, one audited transition per step) so the guarantees are the
same ones the scheduler already keeps: everything survives a restart via
rows, and nothing runs twice.

One cycle, in order:

1. kill-switch — ``proactive.enabled`` is read live; off means nothing
   happens (the loop still spins, so /resume needs no restart);
2. crash recovery — pending rows (re-armed from ``running`` at boot)
   run before anything new is detected, because their keys are already
   taken and detection can never re-claim them;
3. budget — ``room`` is zero when any daily cap is spent: skip, never
   crash, never spend;
4. detect — every enabled skill is asked what it found;
5. score and select — deterministic: the skill's own estimate times the
   feedback weight derived from the last 30 days, highest first, at most
   the budget's room;
6. per task: claim (the unique index refuses a duplicate opportunity),
   plan, run, store the result, charge the budget.

The anomaly monitor watches how runs come back: three refused runs from
one skill, or three discards in a row, flips ``proactive.enabled`` off
through the config store — a pause that survives restarts — and sends one
plain notification. The model is nowhere in any of this: skills decide
what's worth doing, deterministic code decides what runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from ..authz.approvals import DENIED
from ..config import AppConfig
from ..connectors.base import TASK_VERDICTS, Attachment
from ..counters import today
from ..llm.types import ToolCall, ToolResult
from ..memory.access import at_revision, revision
from ..memory.timewindow import quiet_hours_match, zone
from ..origin import OriginKind, TurnOrigin, use_origin
from ..scope import require_access, use_scope
from .budget import Budget
from .store import Opportunity, ProactiveStore, ProactiveTask

log = logging.getLogger("aether.proactive")

# how many bad outcomes in a row before the worker pauses itself
_AUTO_PAUSE_STREAK = 3

_PAUSE_NOTE = (
    "I paused the background worker — too many tasks came back wrong. "
    "Say /resume to start it again."
)

Notifier = Callable[[str], Awaitable[None]]
Pauser = Callable[[], Awaitable[None]]
Executor = Callable[[ToolCall], Awaitable[ToolResult]]
# (task id, plain-words result, which one-tap verdicts apply) — the
# result notification, routed through the loop so it rides the same
# interruption budget as every other unprompted word. The attachment
# arrives as a keyword-only argument, and only when the result carries
# media that is still stored
Presenter = Callable[..., Awaitable[None]]
# decide a parked approval and carry the fresh verdict out — the loop's own
# path, so a carried-out action gets its trace, its audit, and its words
ApprovalCarrier = Callable[[int, str], Awaitable[Any]]

# the read-only vocabulary the planning phases (detect, plan) may use —
# memory and workspace reads plus the web research pair. Everything
# else is a change, and changes wait for the run phase; this gate is
# code, so a policy ALLOW during planning still cannot carry a write.
READ_TOOLS = frozenset(
    {
        "memory_search",
        "memory__search",
        "workspace_read",
        "workspace__read",
        "workspace_search",
        "workspace__search",
        "web_fetch",
        "web__fetch",
        "web_search",
        "web__search",
        "look_at_media",
        "media__view",
    }
)


def read_only(executor: Executor, registry=None, config=None) -> Executor:
    """The planning-phase executor: reads pass through untouched, a write
    is refused in plain words before the policy is even asked — the phase
    gate, deterministic, in the orchestrator rather than the prompt."""

    async def guarded(call: ToolCall) -> ToolResult:
        from ..tools.manifest import manifest_for

        if registry is not None:
            tool = registry.resolve(call.name)
            eligible = (
                tool
                and tool.kind == "native"
                and tool.spec.behavior.background
                and registry.available(call.name)
            )
        else:
            manifest = manifest_for(call.name)
            eligible = manifest and manifest.behavior.background
        if not eligible or call.name not in READ_TOOLS or (config and not config.proactive.enabled):
            return ToolResult(
                call.id,
                call.name,
                "Planning can only look things up. Changes need to wait.",
                status="refused",
            )
        return await executor(call)

    return guarded


@dataclass
class RunOutcome:
    """What one run came back with. ``refused`` marks a run the policy
    gate stopped outright — a denied action — which the anomaly monitor
    counts separately from a failure, because it means the skill keeps
    proposing things it may not do. ``failed`` marks a run that happened
    and produced no result — a job that failed its own way — so the row
    fails honestly while still charging what the run truly spent.
    ``approval_id`` names the parked action a run staged, when it did —
    the one the task's Approve button carries out after revalidation."""

    summary: str
    provider: str = ""
    tokens: int = 0
    sandbox_seconds: int = 0
    refused: bool = False
    failed: bool = False
    approval_id: int | None = None
    informational: bool = False
    silent: bool = False
    notice: str | None = None
    private_chats: tuple[str, ...] = ()
    unresolved: str | None = None
    measurement: tuple[str, int] | None = None
    suggestion_event: int | None = None


class SkillSource(Protocol):
    """The slice of a skill the worker orchestrates — the full contract
    (sensitivity, declared actions, revalidation, plain-words summary)
    lives with the skills themselves; this is the worker's read of it.
    The executor detect and plan receive is read-gated (see ``read_only``);
    run receives the full one, where the policy still parks anything
    outbound."""

    name: str

    async def detect(self, profile: Any, events: Any, executor: Executor | None) -> list[Any]: ...

    async def plan(
        self, opportunity: Any, profile: Any, executor: Executor | None
    ) -> dict[str, Any]: ...

    async def run(
        self, task: ProactiveTask, workbench: Any, executor: Executor | None
    ) -> RunOutcome: ...

    async def revalidate(self, opportunity: Any, profile: Any, events: Any) -> bool: ...


class ProactiveWorker:
    """Background loop: re-arm on boot, then one cycle per interval."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        budget: Budget,
        config: AppConfig,
        skills: Sequence[SkillSource] = (),
        events: Any = None,
        workspace: Any = None,
        workbench: Any = None,
        executor: Any = None,
        registry: Any = None,
        work: Any = None,
        attention: Any = None,
        notify: Notifier | None = None,
        deliver_draft=None,
        pause: Pauser | None = None,
        present: Presenter | None = None,
        approvals: Any = None,
        carry_out: ApprovalCarrier | None = None,
        media: Any = None,
    ) -> None:
        self._store = store
        self._attention = attention
        self._work = work
        self._budget = budget
        self._config = config  # THE live object — enabled and limits read per cycle
        self._skills = list(skills)
        self._events = events
        self._workspace = workspace
        self._workbench = workbench
        self._executor = executor
        # the planning phases never see the full executor — reads only
        self._read_executor = (
            read_only(executor, registry, config) if executor is not None else None
        )
        self._notify = notify
        self._deliver_draft = deliver_draft
        self._pause = pause
        self._present = present
        self._approvals = approvals
        self._carry_out = carry_out
        # the encrypted media store — read-only here: a result row that
        # carries a media id sends the file with the words
        self._media = media
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        # the anomaly monitor's streaks — ephemeral by design: the pause
        # itself is durable (it lives in config), the counting is not
        self._refuse_streaks: dict[str, int] = {}
        self._discard_streak = 0
        self._paused_note_sent = False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run_forever(), name="proactive-worker")

    def new_mail(self) -> None:
        # Coalesce mail batches. The durable events are the source of truth on restart.
        if self._config.proactive.enabled and "preparation" in self._config.proactive.skills:
            self._wake.set()

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        task, self._task = self._task, None
        if task is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)

    async def run_forever(self) -> None:
        # re-arm: rows a crashed boot left running go back to pending so
        # this boot's first cycle retries them — restart survival is the
        # whole point of persisting the lifecycle in rows
        requeued = await self._store.requeue_running()
        if requeued:
            log.info("re-arming %d proactive task(s) left running by a previous boot", requeued)
        loop = asyncio.get_running_loop()
        next_cycle = 0.0
        while not self._stop.is_set():
            self._wake.clear()
            incoming_only = loop.time() < next_cycle
            try:
                ran = await self.cycle(incoming_only=incoming_only)
                if ran:
                    log.info("proactive cycle ran %d task(s)", ran)
            except Exception:
                log.exception("proactive cycle failed — retrying next interval")
            if not incoming_only:
                next_cycle = loop.time() + max(1, self._config.proactive.interval_minutes * 60)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=next_cycle - loop.time())
        log.info("proactive worker stopped")

    # -- one cycle ---------------------------------------------------------------

    async def cycle(self, *, incoming_only=False) -> int:
        """One detect → score → select → run pass. Returns how many tasks
        ran. Every gate is read live, so a chat-made change applies from
        the next cycle without a restart."""
        if not self._config.proactive.enabled:
            return 0
        if access := getattr(self._events, "access", None):
            rev, preferences = await access.read()
            if preferences.restricted:
                return 0
            with at_revision(rev), use_scope(None, lambda: access.current(rev)):
                if incoming_only:
                    return await self._cycle(incoming_only=True)
                delegated = preferences.allows("delegation")
                ran = await self._cycle(delegated=delegated)
                if (
                    delegated
                    and self._attention
                    and self._config.continuity_ceiling == "delegation"
                    and self._config.proactive.enabled
                ):
                    with use_origin(TurnOrigin(OriginKind.UNPROMPTED, {})):
                        await self._attention.tick()
                return ran
        with use_scope(None):
            return await self._cycle(incoming_only=incoming_only)

    def _task_skill(self, task: ProactiveTask) -> SkillSource | None:
        return next((s for s in self._skills if s.name == task.skill), None)

    @staticmethod
    def _opportunity(task: ProactiveTask) -> Opportunity:
        return Opportunity(
            key=task.opportunity_key, skill=task.skill, label=task.label, detail=task.opportunity
        )

    def _defer_suggestion(self, skill: SkillSource | None, details=None) -> bool:
        # In automatic mode preparation can run overnight. Only presentation waits.
        if getattr(skill, "name", None) == "preparation" and (details or {}).get(
            "incoming_messages"
        ):
            return False
        # Keep the evidence live, not a stale prewritten night digest.
        return getattr(skill, "live_suggestion", False) and quiet_hours_match(
            self._config.agent.quiet_hours, datetime.now(zone(self._config.memory.default_timezone))
        )

    async def _cycle(self, *, delegated=False, incoming_only=False):
        if not self._config.proactive.enabled:
            return 0
        day = today()
        ran = 0

        if (
            not incoming_only
            and self._deliver_draft
            and "preparation" in self._config.proactive.skills
            and not self._quiet()
        ):
            await self._resume_decisions(day)

        # crash recovery first: pending rows run before new detection —
        # their keys are taken, so nothing else can ever pick them up
        for task in [] if incoming_only else await self._store.pending():
            if revision() is not None and task.memory_revision != revision():
                await self._store.fail(task.id, "Access changed before this task could resume.")
                continue
            if self._defer_suggestion(self._task_skill(task), task.opportunity):
                continue
            if await self._budget.room(day) <= 0:
                log.info("proactive cycle skipped: %s", await self._budget.exhausted(day))
                return ran
            ran += await self._dispatch_task(task, day)

        if delegated and self._work and self._config.continuity_ceiling == "delegation":
            from .delegation import advance

            with use_origin(TurnOrigin(OriginKind.UNPROMPTED, {})):
                ran += await advance(self._work, self._budget)

        if incoming_only:
            if "preparation" not in self._config.proactive.skills:
                return 0
            skill = next((s for s in self._skills if s.name == "preparation"), None)
            if not skill or await self._budget.room(day) <= 0:
                return 0
            found = await skill.detect_incoming(self._events)
        else:
            found = await self._detect()
        if not found:
            return ran

        # deterministic scoring: the skill's own estimate, biased by what
        # the user's feedback said about that skill over the last month
        weights = await self._store.feedback_weights()
        found.sort(
            key=lambda opp: (opp.score * weights.get(opp.skill, 1.0), opp.key),
            reverse=True,
        )
        for opp in found:
            if await self._budget.room(day) <= 0:
                break
            await require_access()
            task = await self._store.claim(
                skill=opp.skill,
                key=opp.key,
                label=opp.label,
                opportunity=opp.detail,
                day=day,
            )
            if task is None:
                continue  # the key was taken — this opportunity is already a task
            ran += await self._dispatch_task(task, day)
        return ran

    async def _detect(self) -> list[Any]:
        """Ask every enabled skill what it found, concurrently — one
        skill's network/DB calls never wait on another's. A skill that
        crashes or names itself out of the configured list is skipped —
        one broken skill can never stop the others."""
        enabled = [
            s
            for s in self._skills
            if s.name in self._config.proactive.skills and not self._defer_suggestion(s)
        ]
        results = await asyncio.gather(
            *(s.detect(self._workspace, self._events, self._read_executor) for s in enabled),
            return_exceptions=True,
        )
        found: list[Any] = []
        for skill, result in zip(enabled, results, strict=True):
            if isinstance(result, BaseException):
                log.exception("proactive skill %s detect failed", skill.name, exc_info=result)
                continue
            found.extend(result)
        return found

    async def _dispatch_task(self, task: ProactiveTask, day: str) -> int:
        # A legacy task in flight must not leave its last daily slot free for
        # a concurrent delegated check. Keep legacy accounting otherwise.
        reserved = self._config.continuity_ceiling == "delegation" and self._work is not None
        if reserved:
            async with self._work.access.pool.acquire() as conn, conn.transaction():
                if not await self._budget.reserve_task(conn, day):
                    return 0
        await self._execute_task(task, day, reserved=reserved)
        return 1

    async def _execute_task(self, task: ProactiveTask, day: str, *, reserved=False) -> None:
        """Claim's other half: plan, run, and settle the row. The row says
        the truth at every step — running while the skill works, done or
        failed after, whatever happened in between."""
        skill = self._task_skill(task)
        if skill is None or skill.name not in self._config.proactive.skills:
            # the skill left the enabled list between claim and run (a
            # /config change mid-cycle) — honest failure, not a silent skip
            await self._store.fail(task.id, "its skill is no longer active")
            return
        await self._store.mark_running(task.id)
        opportunity = self._opportunity(task)
        try:
            await require_access()
            plan = task.plan if getattr(skill, "resume_plan", False) else None
            if not plan:
                plan = await skill.plan(opportunity, self._workspace, self._read_executor)
            await require_access()
            await self._store.set_plan(task.id, plan)
            task.plan = plan
            # A pending job can outlive the profile entry or file that justified it.
            if (
                not await skill.revalidate(opportunity, self._workspace, self._events)
                or not self._config.proactive.enabled
                or skill.name not in self._config.proactive.skills
            ):
                await self._store.fail(task.id, "This task is no longer current.")
                return
            with use_origin(TurnOrigin(OriginKind.UNPROMPTED, {"task_id": task.id})):
                await require_access()
                outcome = await skill.run(task, self._workbench, self._executor, self._notify)
        except Exception as exc:
            log.exception("proactive task %d failed", task.id)
            await self._store.fail(task.id, str(exc)[:200])
            return
        if outcome.refused:
            await self._store.fail(task.id, outcome.summary)
            await self._observe(task.skill, "refused")
            return
        if outcome.failed:
            # the run happened and came back without a result — the row
            # says so, and whatever it truly spent is still charged, so
            # the daily brakes never undercount real work
            await self._store.fail(task.id, outcome.summary)
            await self._budget.charge(
                day,
                tasks=0 if reserved else 1,
                tokens=outcome.tokens,
                sandbox_seconds=outcome.sandbox_seconds,
            )
            return
        status = "waiting" if outcome.approval_id is not None else outcome.unresolved or "done"
        await self._store.finish(task.id, outcome.summary, outcome.provider, status=status)
        if outcome.approval_id is not None:
            # the staged action's id joins the plan blob before the result
            # notification ships, so the Approve tap can always find it
            await self._store.link_approval(task.id, outcome.approval_id)
        await self._budget.charge(
            day,
            tasks=0 if reserved else 1,
            tokens=outcome.tokens,
            sandbox_seconds=outcome.sandbox_seconds,
        )
        if status == "done":
            await self._observe(task.skill, "ok")
        if not outcome.silent:
            await self._present_result(task, outcome, day)

    def _quiet(self) -> bool:
        return quiet_hours_match(
            self._config.agent.quiet_hours, datetime.now(zone(self._config.memory.default_timezone))
        )

    async def _resume_decisions(self, day: str) -> None:
        # No new model call. Only the original chats, and only while access and
        # directions still match. Never replay messages after an uncertain send.
        for task in await self._store.recent_checks("preparation"):
            plan = task.plan or {}
            if (
                not plan.get("decision_pending")
                or task.feedback
                or task.memory_revision != (revision() or 0)
            ):
                continue
            if not await self._budget.notify_room(day):
                break
            skill = self._task_skill(task)
            if not skill or not await skill.revalidate(
                self._opportunity(task), self._workspace, self._events
            ):
                continue
            await self._present_result(
                task,
                RunOutcome(
                    "Prepared private work.",
                    informational=True,
                    private_chats=tuple(plan["chats"]),
                    notice=plan["decision"],
                ),
                day,
            )

    async def _present_result(self, task: ProactiveTask, outcome: RunOutcome, day: str) -> None:
        """Ship the result to the user under the notification cap — the
        same daily-brake discipline as everything else the worker spends.
        A run that staged an action carries all three verdicts; a plain
        result carries the two that mean something (there is nothing to
        revise — the work is done). Refused and failed rows stay in the
        panel: no verdict applies to work that never finished."""
        if outcome.private_chats:
            if self._quiet():
                return
            if not self._deliver_draft or not outcome.notice:
                return
        elif (self._notify if outcome.informational else self._present) is None:
            return
        if (
            outcome.suggestion_event
            and outcome.informational
            and self._attention
            and self._config.continuity_ceiling == "delegation"
            and await self._attention.quiet_suggestion(outcome.suggestion_event)
        ):
            return
        if self._config.continuity_ceiling == "delegation":
            day = today(datetime.now(zone(self._config.memory.default_timezone)))
        options = (
            ("approve", "revise", "discard")
            if outcome.approval_id is not None
            else ("approve", "discard")
        )
        # a result that carries a stored file sends the file itself with
        # the words; a blob that's gone (evicted, purged) means the words
        # go alone, with a plain note saying so — nothing raises on a
        # missing blob
        text = outcome.notice or outcome.summary
        attachment = None
        if task.media_id is not None and self._media is not None:
            record = await self._media.get(task.media_id)
            if record is None:
                text = f"{outcome.summary}\n\n(the file that went with this is no longer stored)"
            else:
                attachment = Attachment.from_record(record)
        media = {"attachment": attachment} if attachment is not None else {}
        try:
            await require_access()
            if not await self._budget.reserve_notice(day):
                log.info("result notification skipped: today's notification cap is spent")
                return
            await require_access()
            if outcome.informational:
                reference = {"task_id": task.id}
                if outcome.suggestion_event or outcome.notice:
                    # Reservation can wait on another writer. Check the source
                    # after that wait, not before, and never queue stale text.
                    skill = self._task_skill(task)
                    if (
                        skill is None
                        or not await skill.revalidate(
                            self._opportunity(task), self._workspace, self._events
                        )
                        or not self._config.proactive.enabled
                        or task.skill not in self._config.proactive.skills
                        or self._defer_suggestion(skill, task.opportunity)
                    ):
                        return
                    reference["live_suggestion"] = True
                with use_origin(TurnOrigin(OriginKind.UNPROMPTED, reference)):
                    if outcome.private_chats:
                        if task.opportunity.get("incoming_messages"):
                            if self._quiet():
                                return
                            reserved = await self._store.take_decision_notice(task.id)
                            if not reserved:
                                return
                            plan = reserved.plan
                            warning = (
                                "Some sources could not be checked. This review is partial.\n\n"
                                if plan.get("partial")
                                else ""
                            )
                            text = (
                                f"{plan['decision']} Nothing has been sent to anyone else.\n\n"
                                f"{warning}{plan['summary']}\n\n{plan['deliverable']}\n\nSources:\n{plan['evidence']}"
                            )

                        # One owner notice, independent receipts. Never fall back to a
                        # replacement account, a group or the ordinary broadcast path.
                        async def deliver(chat):
                            try:
                                await require_access()
                                if await self._deliver_draft(chat, text):
                                    await self._store.mark_delivered(task.id, chat)
                            except Exception:
                                log.warning(
                                    "Private delivery for task %d could not be confirmed", task.id
                                )

                        await asyncio.gather(*(deliver(chat) for chat in outcome.private_chats))
                    else:
                        await self._notify(text)
            else:
                await self._present(task.id, text, options, **media)
        except Exception:
            log.exception("result notification for task %d failed", task.id)

    # -- the anomaly monitor -------------------------------------------------------

    async def _observe(self, skill: str, outcome: str) -> None:
        """One run outcome into the monitor. 'ok' resets both streaks;
        'refused' builds the per-skill streak; 'discarded' the global one.
        The third in a row trips the auto-pause, once."""
        if outcome == "ok":
            self._refuse_streaks.pop(skill, None)
            self._discard_streak = 0
            return
        if outcome == "refused":
            streak = self._refuse_streaks.get(skill, 0) + 1
            self._refuse_streaks[skill] = streak
            why = f"{skill} keeps proposing actions it isn't allowed to take"
        elif outcome == "discarded":
            self._discard_streak += 1
            streak = self._discard_streak
            why = "too many of its results came back unwanted"
        else:  # pragma: no cover — the vocabulary is the worker's own
            return
        if streak >= _AUTO_PAUSE_STREAK:
            await self._trip_pause(why)

    async def _trip_pause(self, why: str) -> None:
        """Flip the durable switch off and say so once. The flag lives in
        the config store, so a restart never silently clears the pause."""
        if self._paused_note_sent:
            return
        self._paused_note_sent = True
        if self._pause is not None:
            with contextlib.suppress(Exception):
                await self._pause()
        if self._notify is not None:
            with contextlib.suppress(Exception):
                await self._notify(_PAUSE_NOTE)
        log.warning("proactive worker auto-paused: %s", why)

    async def note_feedback(self, skill: str, feedback: str) -> None:
        """A task verdict from outside the cycle — the one-tap buttons on
        a result notification. An approval breaks a streak the same way a
        good run does; a discard builds the global one; revised is a
        correction, not a rejection, and counts toward neither."""
        if feedback == "approved":
            await self._observe(skill, "ok")
        elif feedback == "discarded":
            await self._observe(skill, "discarded")

    # -- the one-tap verdicts on a result ----------------------------------------

    # the button verbs, mapped onto the feedback the row stores — keys
    # always match TASK_VERDICTS, the one source every surface's buttons
    # share, so an added or renamed verb can't desync from here
    _VERDICTS = dict(zip(TASK_VERDICTS, ("approved", "revised", "discarded"), strict=True))

    async def decide_task(self, task_id: int, decision: str) -> str | None:
        """The one-tap verdict on a finished task's result. Returns None
        when the tap applied (its outcome is the acknowledgment — the
        carried-out action's own words, or the button going quiet), or a
        short plain-words note when it didn't, so a stale or double tap
        is never met with silence.

        Approve carries out the task's staged action — but never blindly:
        the skill revalidates live state first, and a draft whose world
        moved on is dropped, not fired. With nothing staged, the verdict
        is the feedback itself: this kind of result was useful. Revise
        parks the task for the user's edited reply and retires the stale
        draft; Discard retires it and says so.
        """
        task = await self._store.get(task_id)
        if task is None:
            return "that task could not be found."
        if task.feedback is not None:
            return "that task was already decided."
        verdict = self._VERDICTS.get(decision)
        if verdict is None:
            return None  # an odd tap — the store's vocabulary is the worker's own
        linked = (task.plan or {}).get("approval_id")

        access = getattr(self._events, "access", None)
        if verdict == "approved" and access and not await access.current(task.memory_revision):
            return "Access changed. Please request a new review. Nothing was sent."
        if verdict == "approved" and linked is not None:
            skill = self._task_skill(task)
            if skill is None or skill.name not in self._config.proactive.skills:
                return "its skill is no longer active."
            fresh = False
            if hasattr(skill, "revalidate"):
                try:
                    fresh = await skill.revalidate(
                        self._opportunity(task),
                        self._workspace,
                        self._events,
                    )
                except Exception:
                    log.exception("revalidating task %d before its approve", task_id)
            if not fresh:
                # the world moved on — the staged action must never fire,
                # and the row says why
                await self._store.record_feedback(task_id, "discarded", note="stale")
                await self._kill_approval(linked)
                return "that had moved on, so I dropped the draft — nothing was sent."
            await self._store.record_feedback(task_id, "approved")
            if self._carry_out is None:
                return "that approval could not be carried out here."
            if access and not await access.current(task.memory_revision):
                return "Access changed. Nothing was sent."
            carried = await self._carry_out(linked, "approve")
            if carried is None:
                # fresh by revalidation but no longer decidable — the
                # approval's own expiry clock ran out first
                return "that approval had expired — the action never ran."
            await self._observe(task.skill, "ok")
            return None  # the carried-out action's own words are the acknowledgment

        if verdict == "approved":
            # a plain result — the verdict is the feedback: keep doing this
            await self._store.record_feedback(task_id, "approved")
            await self._observe(task.skill, "ok")
            return "noted — I'll keep doing things like that."

        if verdict == "revised":
            await self._store.record_feedback(task_id, "revised")
            await self._kill_approval(linked)  # the draft as staged is dead
            return "noted — send me the corrected version and I'll take it from there."

        # discard — whatever was staged must never fire
        await self._store.record_feedback(task_id, "discarded")
        await self._kill_approval(linked)
        await self._observe(task.skill, "discarded")
        return "dropped — I'll do less of that."

    async def _kill_approval(self, approval_id: Any) -> None:
        """Retire a task's staged action quietly — decided denied in the
        store so its own one-tap buttons can never fire it later. The
        verdict's acknowledgment comes from the task path, not a second
        dismissal message."""
        if approval_id is None or self._approvals is None:
            return
        with contextlib.suppress(Exception):
            await self._approvals.decide(approval_id, DENIED)
