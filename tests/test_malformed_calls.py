from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from fakes import FakeProvider

from aether.llm.agent import run_tool_loop
from aether.llm.anthropic_provider import turn_from_anthropic
from aether.llm.base import ProviderError
from aether.llm.gemini_provider import messages_to_gemini, turn_from_gemini
from aether.llm.groq_provider import GroqProvider
from aether.llm.nvidia_provider import NvidiaProvider
from aether.llm.ollama_provider import OllamaProvider
from aether.llm.openai_provider import messages_to_openai, turn_from_openai
from aether.llm.types import ToolResult, Turn, WireSpec


def chat(raw, finish="tool_calls", ids=("a",)):
    calls = [NS(id=i, function=NS(name="write", arguments=raw)) for i in ids]
    return NS(choices=[NS(message=NS(content="done", tool_calls=calls), finish_reason=finish)])


def anthropic(raw, finish="tool_use"):
    return turn_from_anthropic(
        NS(content=[NS(type="tool_use", id="a", name="write", input=raw)], stop_reason=finish)
    )


def gemini(raw, finish="STOP"):
    part = NS(function_call=NS(name="write", id="a", args=raw), thought_signature="signed")
    return turn_from_gemini(NS(candidates=[NS(content=NS(parts=[part]), finish_reason=finish)]))


@pytest.mark.parametrize(
    "parse,raw",
    [
        *(
            (lambda x: turn_from_openai(chat(x)), x)
            for x in (None, " ", '{"private":', "[]", "null", '{"x":{"a":1,"a":2}}', '{"n":NaN}')
        ),
        *((parse, x) for parse in (anthropic, gemini) for x in (None, [], [["x", 1]], "")),
    ],
)
async def test_invalid_arguments_allow_repair(parse, raw):
    turn = parse(raw)
    execute = AsyncMock(return_value=ToolResult("a", "write", "ok"))
    final, history = await run_tool_loop(
        FakeProvider([turn, Turn(text="repaired")]), "", [], [], execute, terminal={"write"}
    )
    execute.assert_not_awaited()
    assert final.text == "repaired"
    (result,) = history[1].blocks
    assert result.is_error and result.status == "error" and result.tool_call_id == "a"
    if isinstance(raw, str) and raw.startswith("{"):
        assert messages_to_openai("", history)[1]["tool_calls"][0]["function"]["arguments"] == raw
        assert raw not in result.content


@pytest.mark.parametrize("turn", [turn_from_openai(chat("{}")), anthropic({}), gemini({})])
async def test_explicit_empty_runs(turn):
    execute = AsyncMock(return_value=ToolResult("a", "write", "ok"))
    await run_tool_loop(FakeProvider([turn, Turn()]), "", [], [WireSpec("write", "Write")], execute)
    execute.assert_awaited_once()
    assert execute.await_args.args[0].arguments == {}


@pytest.mark.parametrize(
    "turn",
    [
        turn_from_openai(chat("{}", "length")),
        anthropic({}, "max_tokens"),
        gemini({}, "MALFORMED_FUNCTION_CALL"),
        turn_from_openai(chat("{}", None)),
        turn_from_openai(chat("{}", ids=("a", ""))),
        turn_from_openai(chat("{}", ids=("a", "a"))),
        turn_from_openai(chat("{}", "length", ())),
    ],
)
async def test_incomplete_or_unpairable_stops_before_execution(turn):
    execute = AsyncMock(return_value=ToolResult("a", "write", "ok"))
    progress = []
    with pytest.raises(ProviderError):
        await run_tool_loop(FakeProvider([turn, Turn()]), "", [], [], execute, progress=progress)
    execute.assert_not_awaited()
    assert progress == []


@pytest.mark.parametrize("provider", [GroqProvider, NvidiaProvider, OllamaProvider])
async def test_inherited_chat_rejects_broken_json(provider):
    create = AsyncMock(return_value=chat("{"))
    client = NS(chat=NS(completions=NS(create=create)))
    turn = await provider(client, "fake").complete("", [], [])
    assert turn.tool_calls[0].parse_error


async def test_mixed_batch_rejects_all_then_runs_correction():
    response = chat("{}", ids=("a", "b"))
    del response.choices[0].message.tool_calls[1].function.arguments
    batch = turn_from_openai(response)
    correction = turn_from_openai(chat("{}", ids=("c",)))
    execute = AsyncMock(return_value=ToolResult("c", "write", "ok"))
    _, history = await run_tool_loop(
        FakeProvider([batch, correction, Turn()]), "", [], [WireSpec("write", "Write")], execute
    )
    execute.assert_awaited_once_with(correction.tool_calls[0])
    assert [(c.id, c.position) for c in batch.tool_calls] == [("a", 0), ("b", 1)]
    assert [(r.tool_call_id, r.is_error) for r in history[1].blocks] == [("a", True), ("b", True)]


async def test_incomplete_wrap_up_is_not_a_reply():
    provider = FakeProvider([turn_from_openai(chat("{}", "length", ()))])
    with pytest.raises(ProviderError):
        await run_tool_loop(provider, "", [], [], AsyncMock(), max_iterations=0)


async def test_signed_repair_preserves_original_id():
    _, history = await run_tool_loop(FakeProvider([gemini(None), Turn()]), "", [], [], AsyncMock())
    proposal, result = messages_to_gemini(history)
    assert proposal["parts"][0]["thought_signature"] == "signed"
    assert proposal["parts"][0]["function_call"]["id"] == "a"
    assert result["parts"][0]["function_response"]["id"] == "a"
