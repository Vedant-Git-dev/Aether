"""Tool-use loop tests with scripted providers — no network, no SDK."""

import asyncio

from fakes import CrashingExecutor, FakeExecutor, FakeProvider

from aether.llm.agent import DEFAULT_MAX_ITERATIONS, run_tool_loop
from aether.llm.types import Message, ToolCall, ToolResult, Turn, Usage, WireSpec


def _spec(name: str = "search") -> WireSpec:
    return WireSpec(name=name, description="test tool", input_schema={"type": "object"})


async def test_multi_tool_call_conversation() -> None:
    provider = FakeProvider(
        [
            Turn(
                text="checking",
                tool_calls=[
                    ToolCall(id="c1", name="memory_search", arguments={"q": "x"}),
                    ToolCall(id="c2", name="note_entity", arguments={"name": "Y"}),
                ],
            ),
            Turn(text="all done"),
        ]
    )
    executor = FakeExecutor(results={"memory_search": "found 2", "note_entity": "noted"})

    final, history = await run_tool_loop(
        provider,
        "sys",
        [Message.user("go")],
        [_spec("memory_search"), _spec("note_entity")],
        executor,
    )

    assert final.text == "all done"
    assert final.tool_calls == []
    # user + assistant proposal + tool results + assistant final
    assert len(history) == 4
    assert [m.role for m in history] == ["user", "assistant", "tool", "assistant"]

    # both calls executed, in order
    assert [c.name for c in executor.calls] == ["memory_search", "note_entity"]

    # the second provider call saw the tool results paired with the calls
    second_call_messages = provider.calls[1][1]
    tool_msg = second_call_messages[-1]
    assert tool_msg.role == "tool"
    results = [b for b in tool_msg.blocks if isinstance(b, ToolResult)]
    assert [(r.tool_call_id, r.content) for r in results] == [
        ("c1", "found 2"),
        ("c2", "noted"),
    ]
    assistant_msg = second_call_messages[-2]
    assert [c.id for c in assistant_msg.tool_calls] == ["c1", "c2"]
    assert assistant_msg.text == "checking"


async def test_loop_forces_wrap_up_turn_at_max_iterations() -> None:
    tool_turns = [
        Turn(text="thinking", tool_calls=[ToolCall(id=f"c{i}", name="search", arguments={"q": i})])
        for i in range(3)
    ]
    provider = FakeProvider(tool_turns + [Turn(text="wrapping up")])
    executor = FakeExecutor()

    final, history = await run_tool_loop(
        provider, "sys", [Message.user("go")], [_spec()], executor, max_iterations=3
    )

    assert final.text == "wrapping up"
    assert len(executor.calls) == 3
    # 3 tool turns + 1 forced text-only turn
    assert len(provider.calls) == 4
    # the forced turn was made without tools
    assert provider.calls[3][2] == []
    # history: user, 3x (assistant + tool), final assistant
    assert [m.role for m in history] == ["user"] + ["assistant", "tool"] * 3 + ["assistant"]


async def test_model_looping_forever_still_terminates() -> None:
    # Script exactly enough turns for one full budget plus wrap-up; if the
    # loop failed to stop it would exhaust the script and raise.
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall(id="c", name="search", arguments={"q": i})])
            for i in range(DEFAULT_MAX_ITERATIONS)
        ]
        + [Turn(text="stopped")]
    )
    executor = FakeExecutor()

    final, _ = await run_tool_loop(provider, "sys", [Message.user("go")], [_spec()], executor)
    assert final.text == "stopped"
    assert len(executor.calls) == DEFAULT_MAX_ITERATIONS


async def test_crashing_executor_becomes_error_result() -> None:
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall(id="c1", name="search", arguments={})]),
            Turn(text="recovered"),
        ]
    )
    executor = CrashingExecutor()

    final, _ = await run_tool_loop(provider, "sys", [Message.user("go")], [_spec()], executor)

    assert final.text == "recovered"
    assert len(executor.calls) == 1
    # the model saw an error result, not silence
    tool_msg = provider.calls[1][1][-1]
    result = tool_msg.blocks[0]
    assert isinstance(result, ToolResult)
    assert result.is_error is True
    assert "internal error" in result.content
    assert result.tool_call_id == "c1"


async def test_error_results_flow_through_untouched() -> None:
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall(id="c1", name="search", arguments={})]),
            Turn(text="handled it"),
        ]
    )

    async def execute(call: ToolCall) -> ToolResult:
        return ToolResult(tool_call_id=call.id, name=call.name, content="boom", is_error=True)

    _, _ = await run_tool_loop(provider, "sys", [Message.user("go")], [_spec()], execute)
    tool_msg = provider.calls[1][1][-1]
    result = tool_msg.blocks[0]
    assert result.is_error is True
    assert result.content == "boom"


async def test_text_only_turn_ends_immediately() -> None:
    provider = FakeProvider([Turn(text="hi")])

    final, history = await run_tool_loop(
        provider, "sys", [Message.user("hello")], [], FakeExecutor()
    )

    assert final.text == "hi"
    assert len(provider.calls) == 1
    assert len(history) == 2


async def test_provider_extra_round_trips_through_history() -> None:
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[ToolCall(id="c1", name="search", arguments={})],
                provider_extra=[{"type": "thinking", "thinking": "deep", "signature": "s"}],
            ),
            Turn(text="done"),
        ]
    )

    _, history = await run_tool_loop(
        provider, "sys", [Message.user("go")], [_spec()], FakeExecutor()
    )

    # the assistant proposal message carries the provider payload verbatim
    assert history[1].provider_extra == [{"type": "thinking", "thinking": "deep", "signature": "s"}]


def test_default_iterations_matches_agent_config() -> None:
    from aether.config import AgentConfig

    assert AgentConfig().max_tool_iterations == DEFAULT_MAX_ITERATIONS


async def test_calls_in_one_proposal_run_side_by_side() -> None:
    order: list[str] = []

    async def execute(call: ToolCall) -> ToolResult:
        order.append(f"start:{call.id}")
        if call.id == "c1":
            # c1 holds out until c2 has started — only possible when the
            # two really run together (bounded, so a regression fails the
            # order assert below instead of hanging the suite)
            for _ in range(100):
                if "start:c2" in order:
                    break
                await asyncio.sleep(0.01)
        order.append(f"end:{call.id}")
        return ToolResult(tool_call_id=call.id, name=call.name, content="ok")

    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall(id="c1", name="search", arguments={"q": "a"}),
                    ToolCall(id="c2", name="search", arguments={"q": "b"}),
                ]
            ),
            Turn(text="done"),
        ]
    )

    final, _ = await run_tool_loop(provider, "sys", [Message.user("go")], [_spec()], execute)

    assert final.text == "done"
    # the second call began before the first ended — side by side, not queued
    assert order.index("start:c2") < order.index("end:c1")
    # the results keep the proposal's own order
    tool_msg = provider.calls[1][1][-1]
    results = [b for b in tool_msg.blocks if isinstance(b, ToolResult)]
    assert [r.tool_call_id for r in results] == ["c1", "c2"]


async def test_an_exact_repeat_in_one_proposal_runs_after_its_first() -> None:
    answered: list[dict] = []

    async def execute(call: ToolCall) -> ToolResult:
        # the repeat guard every real executor runs: a call identical to
        # one already answered gets its own refusal, on its own record
        seen = any(a["name"] == call.name and a["args"] == call.arguments for a in answered)
        answered.append({"name": call.name, "args": dict(call.arguments)})
        if seen:
            return ToolResult(
                tool_call_id=call.id, name=call.name, content="already did that this turn"
            )
        return ToolResult(tool_call_id=call.id, name=call.name, content="did it")

    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall(id="c1", name="search", arguments={"q": "x"}),
                    ToolCall(id="c2", name="search", arguments={"q": "x"}),
                    ToolCall(id="c3", name="note_entity", arguments={"name": "Y"}),
                ]
            ),
            Turn(text="done"),
        ]
    )

    final, _ = await run_tool_loop(
        provider, "sys", [Message.user("go")], [_spec("search"), _spec("note_entity")], execute
    )

    assert final.text == "done"
    # every call reached the executor exactly once — the repeat included,
    # and only after its first finished
    assert [a["name"] for a in answered] == ["search", "search", "note_entity"]
    tool_msg = provider.calls[1][1][-1]
    results = [b for b in tool_msg.blocks if isinstance(b, ToolResult)]
    assert [r.tool_call_id for r in results] == ["c1", "c2", "c3"]
    assert [r.content for r in results] == ["did it", "already did that this turn", "did it"]


async def test_usage_is_summed_across_the_tool_loop() -> None:
    provider = FakeProvider(
        [
            Turn(
                text="checking",
                tool_calls=[ToolCall(id="c1", name="search", arguments={"q": "x"})],
                usage=Usage(input_tokens=100, output_tokens=10, cache_read_tokens=60),
            ),
            Turn(
                text="done",
                usage=Usage(input_tokens=120, output_tokens=5, cache_read_tokens=100),
            ),
        ]
    )
    executor = FakeExecutor(results={"search": "found"})

    final, _ = await run_tool_loop(
        provider,
        "sys",
        [Message.user("go")],
        [_spec()],
        executor,
    )

    assert final.usage == Usage(
        input_tokens=220,
        output_tokens=15,
        cache_read_tokens=160,
    )


async def test_duplicate_ids_abort_before_dispatch():
    import pytest

    from aether.llm.base import ProviderError

    executor = FakeExecutor()
    provider = FakeProvider(
        [Turn(tool_calls=[ToolCall("a", "search"), ToolCall("a", "search")]), Turn(text="done")]
    )
    with pytest.raises(ProviderError, match="pair"):
        await run_tool_loop(provider, "", [], [_spec()], executor)
    assert not executor.calls


async def test_repeated_error_after_resume_forces_wrap_up():
    async def fail(call):
        return ToolResult(call.id, call.name, call.id, is_error=True)

    def batch(i):
        return Turn(tool_calls=[ToolCall(i, "search", {"q": "x", "_plain": i})])

    first = FakeProvider([batch("a"), Turn(text="end")])
    _, history = await run_tool_loop(first, "", [], [_spec()], fail)
    resumed = FakeProvider([batch("b"), Turn(text="stop")])
    await run_tool_loop(resumed, "", history[:-1], [_spec()], fail)
    assert resumed.calls[-1][2] == []


async def test_resume_spends_remaining_rounds_only():
    provider = FakeProvider([Turn(tool_calls=[ToolCall("a", "search")]), Turn(text="done")])
    _, history = await run_tool_loop(provider, "", [], [_spec()], FakeExecutor())
    resumed = FakeProvider([Turn(text="stop")])
    await run_tool_loop(resumed, "", history[:-1], [_spec()], FakeExecutor(), max_iterations=1)
    assert resumed.calls[0][2] == []


async def test_batch_capacity_and_order():
    from aether.config import AgentConfig

    limits = AgentConfig(max_calls_per_batch=3, max_parallel_reads=2)
    running = peak = 0
    seen = []

    async def read(call):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        seen.append(call.id)
        await asyncio.sleep(0)
        running -= 1
        return ToolResult(call.id, call.name, "ok")

    calls = [ToolCall(str(i), "search", {"q": i}) for i in range(4)]
    provider = FakeProvider([Turn(tool_calls=calls), Turn(tool_calls=calls[:3]), Turn(text="done")])
    _, history = await run_tool_loop(provider, "", [], [_spec()], read, limits=limits)
    assert seen == ["0", "1", "2"] and peak == 2
    assert [r.tool_call_id for r in history[1].blocks] == ["0", "1", "2", "3"]
    assert all(r.is_error for r in history[1].blocks)


async def test_changing_cursor_counts_as_progress():
    from aether.tools.result import ToolOutcome

    async def read(call):
        return ToolResult.from_outcome(
            call.id, call.name, ToolOutcome("ok", "page", cursor=call.id)
        )

    provider = FakeProvider(
        [Turn(tool_calls=[ToolCall(i, "search")]) for i in "abc"] + [Turn(text="done")]
    )
    await run_tool_loop(provider, "", [], [_spec()], read)
    assert all(specs for _, _, specs in provider.calls)


async def test_provider_cannot_expand_its_offer():
    class ChangedOffer(FakeProvider):
        async def complete(self, system, messages, tools):
            tools.append(_spec("write"))
            return await super().complete(system, messages, tools)

    provider = ChangedOffer([Turn(tool_calls=[ToolCall("w", "write")]), Turn(text="stop")])
    executor = FakeExecutor()
    _, history = await run_tool_loop(provider, "", [], [], executor)
    assert not executor.calls
    assert history[1].blocks[0].status == "refused"
