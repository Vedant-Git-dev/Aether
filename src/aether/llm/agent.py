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

from ..outbound import is_deliverable
from .base import Provider, ProviderError
from .types import Message, ToolCall, ToolResult, Turn, Usage, WireSpec

log = logging.getLogger("aether.llm.agent")

ToolExecutor = Callable[[ToolCall], Awaitable[ToolResult]]

DEFAULT_MAX_ITERATIONS = 12

#: Callable that maps (already-active tool names, conversation so far) ->
#: the next call's tool list. Injected by the agent loop so tools loaded
#: mid-turn join the next completion.
ToolGate = Callable[[set[str], list[Message]], list[WireSpec]]


def _check_turn(turn: Turn) -> None:
    if turn.stop_reason not in ("tool_use", "end_turn") or (
        turn.stop_reason == "tool_use" and not turn.tool_calls
    ):
        raise ProviderError("Incomplete model response")
    seen = set()
    for call in turn.tool_calls:
        if any(not isinstance(v, str) or not v.strip() for v in (call.id, call.name)) or (
            call.position is not None and call.id in seen
        ):
            raise ProviderError(f"Cannot pair tool call at position {call.position}")
        seen.add(call.id)


async def run_tool_loop(
    provider: Provider,
    system: str,
    messages: list[Message],
    tools: list[WireSpec] | ToolGate,
    execute: ToolExecutor,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    progress: list[Message] | None = None,
    terminal: frozenset[str] | set[str] | None = None,
) -> tuple[Turn, list[Message]]:
    """Run reason -> act -> observe until the model replies without tool calls.

    `execute` runs each proposed ToolCall (the caller interposes the authz
    gate there) and returns a ToolResult. Tool errors are fed back to the
    model as error results instead of crashing the loop. The calls in one
    proposal run concurrently — they are independent asks; an exact repeat
    inside the same proposal waits out its first and then runs too, so
    per-call guards in `execute` answer every call individually.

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
    for _ in range(max_iterations):
        offered = tools(active, history) if callable(tools) else list(tools)
        turn = await provider.complete(system, history, offered)
        total = total + turn.usage
        _check_turn(turn)
        if not turn.tool_calls:
            # a blank or a bare placeholder never joins the history: it is
            # not words the model said, and putting it back in would feed
            # the stand-in to the very next call
            if is_deliverable(turn.text):
                history.append(Message.assistant(turn.text))
            turn.usage = total
            return turn, history

        # Record the proposal, then execute every call and feed results back.
        history.append(Message.assistant(turn.text, turn.tool_calls, turn.provider_extra))
        if any(call.parse_error for call in turn.tool_calls):
            history.append(
                Message.tool_results(
                    [
                        ToolResult(
                            call.id,
                            call.name,
                            call.parse_error or "Another call had invalid arguments. No calls ran.",
                            is_error=True,
                            status="error",
                        )
                        for call in turn.tool_calls
                    ]
                )
            )
            continue
        active.update(c.name for c in turn.tool_calls)  # called tools stay offered

        # one proposal's calls are independent asks — they run side by
        # side, so a slow one delays nothing else. Exact repeats inside
        # the batch are held back: each runs only after its first
        # finished, so per-call guards in the executor (dedup, repeat
        # refusals) answer it exactly as a later iteration's repeat
        first_of: list[int] = []
        distinct: list[int] = []
        for pos, call in enumerate(turn.tool_calls):
            repeat = next(
                (
                    q
                    for q in distinct
                    if turn.tool_calls[q].name == call.name
                    and turn.tool_calls[q].arguments == call.arguments
                ),
                None,
            )
            first_of.append(pos if repeat is None else repeat)
            if repeat is None:
                distinct.append(pos)

        async def _guarded(call: ToolCall) -> ToolResult:
            try:
                return await execute(call)
            except Exception:
                log.exception("tool %s raised during execution", call.name)
                return ToolResult(
                    tool_call_id=call.id,
                    name=call.name,
                    content="internal error: the tool raised during execution",
                    is_error=True,
                    status="error",
                )

        batch = await asyncio.gather(*(_guarded(turn.tool_calls[p]) for p in distinct))
        by_pos = dict(zip(distinct, batch, strict=True))
        results: list[ToolResult] = []
        for pos, call in enumerate(turn.tool_calls):
            if first_of[pos] == pos:
                results.append(by_pos[pos])
            else:
                # the repeat of a call this batch already ran — executed
                # now, in order, so its own result and the executor's
                # record of it are real
                results.append(await _guarded(call))
        history.append(Message.tool_results(results))
        # A terminal outcome tool ends the turn. The caller records the
        # typed outcome from its call record; letting the model keep going
        # would invite a second, differently worded delivery.
        if terminal and any(
            result.name in terminal and result.status == "ok" for result in results
        ):
            turn.usage = total
            return turn, history

    # Iteration budget exhausted with the model still proposing tools: force
    # a text-only wrap-up turn so the conversation ends in words, not an
    # open tool chain.
    log.warning(
        "tool loop reached max_iterations=%d — forcing a wrap-up turn without tools",
        max_iterations,
    )
    turn = await provider.complete(system, history, tools=[])
    total = total + turn.usage
    _check_turn(turn)
    if turn.tool_calls:
        raise ProviderError("Unexpected tool calls in text-only response")
    if is_deliverable(turn.text):
        history.append(Message.assistant(turn.text))
    turn.usage = total
    return turn, history
