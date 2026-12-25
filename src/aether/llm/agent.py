"""The provider-agnostic tool-use loop.

Manual — not an SDK tool runner — on purpose: the loop must interpose
between "the model proposes a tool call" and "the tool executes" so every
call passes through the deterministic authorization gate, and it must
behave identically across all four providers.

The executor is injected: the caller wraps real tool execution with the
authz check, approvals, and audit before handing it here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace

from ..config import AgentConfig
from ..outbound import is_deliverable
from ..scope import require_access
from ..tools.model import FieldError, digest, validate_arguments
from ..tools.pages import fit_history
from .base import Provider, ProviderError
from .types import Message, ToolCall, ToolResult, Turn, Usage, WireSpec

log = logging.getLogger("aether.llm.agent")

ToolExecutor = Callable[[ToolCall], Awaitable[ToolResult]]
RepeatGate = Callable[[ToolCall], Awaitable[ToolResult | None]]

DEFAULT_MAX_ITERATIONS = AgentConfig().max_tool_iterations

#: Callable that maps (already-active tool names, conversation so far) ->
#: the next call's tool list. Injected by the agent loop so tools loaded
#: mid-turn join the next completion.
ToolGate = Callable[[set[str], list[Message]], list[WireSpec]]


def text_only_system(system: str) -> str:
    return system + (
        "\n\nFinal response only. Tool use has ended. This overrides instructions to "
        "call a tool even for messaging or questions. Return only public plain text, "
        "never internal notes. Report only confirmed results. If blocked, explain "
        "what remains or ask for missing details. Do not propose another action."
    )


def _check_turn(turn: Turn) -> None:
    if turn.stop_reason not in ("tool_use", "end_turn") or (
        turn.stop_reason == "tool_use" and not turn.tool_calls
    ):
        raise ProviderError("Incomplete model response")
    seen = set()
    for call in turn.tool_calls:
        if (
            any(not isinstance(v, str) or not v.strip() for v in (call.id, call.name))
            or call.id in seen
        ):
            raise ProviderError(f"Cannot pair tool call at position {call.position}")
        seen.add(call.id)


@dataclass
class _Progress:
    seen: set[str] = field(default_factory=set)
    effects: dict[str, ToolResult] = field(default_factory=dict)
    stalled: int = 0
    rounds: int = 0

    def remember_effect(self, call: ToolCall, result: ToolResult) -> None:
        if call.effect and result.status in ("ok", "empty", "partial", "pending", "uncertain"):
            self.effects[call.intent_key] = result

    def observe(self, batch: list[ToolCall], results: list[ToolResult]) -> None:
        self.rounds += 1
        before = len(self.seen)
        for call, result in zip(batch, results, strict=True):
            outcome = result.outcome
            self.remember_effect(call, result)
            self.seen.add(
                digest(
                    [
                        call.intent_key,
                        outcome.status,
                        outcome.code,
                        outcome.cursor,
                        outcome.receipt,
                        outcome.data,
                        outcome.pending_ref,
                        outcome.operation_id,
                    ]
                )
            )
        self.stalled = self.stalled + 1 if len(self.seen) == before else 0


async def _dispatch(
    turn: Turn,
    blocked: dict[str, ToolResult],
    execute: ToolExecutor,
    state: _Progress,
    limits: AgentConfig,
    repeat_gate: RepeatGate | None,
) -> list[ToolResult]:
    batch = turn.tool_calls
    capacity = asyncio.Semaphore(limits.max_parallel_reads)
    runnable = [c for c in batch if c.id not in blocked]
    locks = {c.intent_key: asyncio.Lock() for c in runnable if not c.effect}
    effects = asyncio.Lock()

    async def guarded(call: ToolCall) -> ToolResult:
        lock = effects if call.effect else locks[call.intent_key]
        async with lock, capacity:
            if call.effect and call.intent_key in state.effects:
                if repeat_gate:
                    refusal = await repeat_gate(call)
                    if refusal is not None:
                        return refusal
                previous = state.effects[call.intent_key]
                if previous.status not in ("ok", "empty"):
                    return replace(previous, tool_call_id=call.id, name=call.name)
                turn.confirm_repeat = True
                return ToolResult(
                    call.id,
                    call.name,
                    "Check the earlier action before repeating it.",
                    status="refused",
                )
            try:
                result = await execute(call)
            except Exception:
                log.exception("tool %s raised during execution", call.name)
                result = (
                    ToolResult(
                        call.id, call.name, "The action could not be confirmed.", status="uncertain"
                    )
                    if call.effect
                    else ToolResult(
                        call.id,
                        call.name,
                        "internal error: the tool raised during execution",
                        is_error=True,
                    )
                )
            state.remember_effect(call, result)
            return replace(result, tool_call_id=call.id, name=call.name)

    answers = iter(await asyncio.gather(*(guarded(c) for c in runnable)))
    return [blocked[c.id] if c.id in blocked else next(answers) for c in batch]


async def run_tool_loop(
    provider: Provider,
    system: str,
    messages: list[Message],
    tools: list[WireSpec] | ToolGate,
    execute: ToolExecutor,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    progress: list[Message] | None = None,
    terminal: frozenset[str] | set[str] | None = None,
    limits: AgentConfig | None = None,
    on_results: Callable[[list[ToolCall], list[ToolResult]], None] | None = None,
    repeat_gate: RepeatGate | None = None,
    preflight: Callable[[list[ToolCall]], Awaitable[dict[str, ToolResult]]] | None = None,
) -> tuple[Turn, list[Message]]:
    """Run reason -> act -> observe until the model replies without tool calls.

    `execute` runs each proposed ToolCall (the caller interposes the authz
    gate there) and returns a ToolResult. Tool errors are fed back to the
    model as error results instead of crashing the loop. Independent reads
    run within capacity. Effects run serially after batch validation.

    `tools` may be a plain list (static) or a ToolGate: called with the
    names already in play before every completion, returning that call's
    tool list — this is how a tools__load result joins the very next
    iteration.

    Returns (final_turn, full_history): the last completion, plus the input
    messages extended with everything the loop appended. When `progress` is
    given, the same history is built inside it instead of a private list —
    a caller that catches a provider failure can resume from exactly where
    the loop stopped, without replaying tools that already ran.
    """
    history = progress if progress is not None else []
    history.extend(messages)
    turn = Turn()
    total = Usage()
    active: set[str] = {t.name for t in tools} if isinstance(tools, list) else set()
    limits = limits.model_copy() if limits else AgentConfig()
    fit_history(history, limits)
    state = _Progress()
    for proposal, reply in zip(history, history[1:], strict=False):
        if reply.role == "tool" and proposal.tool_calls:
            state.observe(proposal.tool_calls, reply.blocks)
            active.update(c.name for c in proposal.tool_calls)
    while state.rounds < max_iterations and state.stalled < limits.max_stalled_rounds:
        offered = tools(active, history) if callable(tools) else list(tools)
        schemas = (
            {spec.name: deepcopy(spec.input_schema) for spec in offered} if not preflight else {}
        )
        await require_access()
        turn = await provider.complete(system, history, offered)
        total = total + turn.usage
        _check_turn(turn)
        turn.confirm_repeat = False
        if not turn.tool_calls:
            # a blank or a bare placeholder never joins the history: it is
            # not words the model said, and putting it back in would feed
            # the stand-in to the very next call
            if is_deliverable(turn.text):
                history.append(Message.assistant(turn.text, provider_extra=turn.provider_extra))
            turn.usage = total
            return turn, history

        # Record the proposal, then execute every call and feed results back.
        history.append(Message.assistant(turn.text, turn.tool_calls, turn.provider_extra))
        batch = turn.tool_calls
        blocked = {}
        reason = ""
        if len(batch) > limits.max_calls_per_batch:
            reason = "Too many calls. Submit a smaller batch."
        elif any(c.parse_error or not isinstance(c.arguments, dict) for c in batch):
            reason = "Another call had invalid arguments. No calls ran."
        elif terminal and sum(c.name in terminal for c in batch) > 1:
            reason = "Choose a single final response."
        if reason:
            blocked = {
                c.id: ToolResult(c.id, c.name, c.parse_error or reason, is_error=True)
                for c in batch
            }
        elif preflight:
            blocked = await preflight(batch)
        else:
            try:
                for c in batch:
                    validate_arguments(schemas[c.name], c.arguments, plain=True)
            except (KeyError, FieldError):
                blocked = {
                    c.id: ToolResult(
                        c.id,
                        c.name,
                        "Choose an offered tool and check its arguments.",
                        status="refused",
                    )
                    for c in batch
                }
        for call in batch:
            if not call.intent_key:
                args = call.arguments
                if isinstance(args, dict):
                    args = {k: v for k, v in args.items() if k != "_plain"}
                call.intent_key = digest([call.name, args])
            if (
                terminal
                and call.name in terminal
                and (len(batch) > 1 or any(v.status != "ok" for v in state.effects.values()))
            ):
                blocked.setdefault(
                    call.id,
                    ToolResult(
                        call.id, call.name, "Observe the other results first.", status="refused"
                    ),
                )
        active.update(c.name for c in batch if c.id not in blocked)
        results = await _dispatch(turn, blocked, execute, state, limits, repeat_gate)
        state.observe(batch, results)
        if on_results:
            on_results(batch, results)
        history.append(Message.tool_results(results))
        fit_history(history, limits)
        if len(batch) == 1 and batch[0].id in blocked and results[0].end_turn:
            # Keep the refused proposal in history, but never use its text
            # as a fallback or ask for a rewrite of a settled outcome.
            return Turn(usage=total), history
        # A terminal outcome tool ends the turn. The caller records the
        # typed outcome from its call record; letting the model keep going
        # would invite a second, differently worded delivery.
        if turn.confirm_repeat or (
            terminal and results[0].name in terminal and results[0].status == "ok"
        ):
            turn.usage = total
            return turn, history

    # Iteration budget exhausted with the model still proposing tools: force
    # a text-only wrap-up turn so the conversation ends in words, not an
    # open tool chain.
    log.warning(
        "requesting a text-only wrap-up after %d tool rounds (%d stalled)",
        state.rounds,
        state.stalled,
    )
    await require_access()
    # Keep the reminder out of stored history. The last tool result alone can
    # prompt a model to continue the call sequence even without declarations.
    reminder = Message.user("Finish now in plain text using only the results above. No tool calls.")
    turn = await provider.complete(text_only_system(system), [*history, reminder], tools=[])
    total = total + turn.usage
    _check_turn(turn)
    if turn.tool_calls:
        # Never execute or replay the proposal, including any accompanying text.
        # Solicited turns already have one guarded retry for an empty reply.
        log.info("discarded a tool proposal during text-only wrap-up")
        return Turn(usage=total), history
    if is_deliverable(turn.text):
        history.append(Message.assistant(turn.text, provider_extra=turn.provider_extra))
    turn.usage = total
    return turn, history
