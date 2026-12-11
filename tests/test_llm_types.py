"""Adapter mapping tests — pure functions, no network, no SDK calls.

These pin the exact wire shapes each provider produces, so a change in a
request body is caught even though the real API is never touched.
"""

from types import SimpleNamespace

import pytest

from aether.llm.anthropic_provider import (
    AnthropicProvider,
    messages_to_anthropic,
    tools_to_anthropic,
    turn_from_anthropic,
)
from aether.llm.base import ProviderError
from aether.llm.failures import classify_provider_failure
from aether.llm.gemini_provider import (
    _schema_to_gemini,
    messages_to_gemini,
    tools_to_gemini,
    turn_from_gemini,
)
from aether.llm.groq_provider import GroqProvider
from aether.llm.nvidia_provider import NvidiaProvider
from aether.llm.openai_provider import (
    OpenAIProvider,
    messages_to_openai,
    tools_to_openai,
    turn_from_openai,
)
from aether.llm.types import (
    AudioBlock,
    ImageBlock,
    Message,
    ToolCall,
    ToolResult,
    Usage,
    VideoBlock,
    WireSpec,
)

# ---------------------------------------------------------------------------
# Anthropic
# ---------------------------------------------------------------------------


def test_anthropic_user_text_and_image() -> None:
    msg = Message.user("hello", images=[ImageBlock(data_b64="abc", media_type="image/png")])
    out = messages_to_anthropic([msg])
    assert out == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hello"},
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": "abc"},
                    # the message-layer cache breakpoint: the reusable prefix
                    # ends at the last block of the last message
                    "cache_control": {"type": "ephemeral"},
                },
            ],
        }
    ]


def test_anthropic_refuses_video_and_audio_loudly() -> None:
    # the wire carries text and images only — a block it can't carry raises
    # here, before any network call, so user media is never silently dropped
    video = Message.user("watch", videos=[VideoBlock(data_b64="abc", media_type="video/mp4")])
    with pytest.raises(ProviderError, match="anthropic wire"):
        messages_to_anthropic([video])
    audio = Message.user("listen", audio=[AudioBlock(data_b64="abc", media_type="audio/ogg")])
    with pytest.raises(ProviderError, match="anthropic wire"):
        messages_to_anthropic([audio])


def test_anthropic_assistant_tool_use_round_trips_thinking() -> None:
    thinking = {"type": "thinking", "thinking": "hm", "signature": "sig"}
    msg = Message.assistant(
        "plan",
        [ToolCall(id="t1", name="search", arguments={"q": "x"})],
        provider_extra=[thinking],
    )
    out = messages_to_anthropic([msg])
    assert out[0]["role"] == "assistant"
    assert out[0]["content"] == [
        thinking,
        {"type": "text", "text": "plan"},
        {
            "type": "tool_use",
            "id": "t1",
            "name": "search",
            "input": {"q": "x"},
            "cache_control": {"type": "ephemeral"},
        },
    ]


def test_anthropic_tool_results_ride_in_user_message() -> None:
    msg = Message.tool_results(
        [ToolResult(tool_call_id="t1", name="search", content="found", is_error=True)]
    )
    out = messages_to_anthropic([msg])
    assert out == [
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [{"type": "text", "text": "found"}],
                    "is_error": True,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    ]


def test_anthropic_empty_messages_are_dropped() -> None:
    out = messages_to_anthropic([Message.assistant(""), Message.user("")])
    assert out == []


def test_anthropic_tools_shape() -> None:
    spec = WireSpec(name="search", description="Search memory", input_schema={"type": "object"})
    assert tools_to_anthropic([spec]) == [
        {
            "name": "search",
            "description": "Search memory",
            "input_schema": {"type": "object"},
            "cache_control": {"type": "ephemeral"},
        }
    ]


def test_anthropic_turn_parsing_skips_thinking_blocks() -> None:
    class FakeThinking:
        type = "thinking"
        thinking = "deep"
        signature = "s"

        def model_dump(self, exclude_none: bool = False) -> dict:
            return {"type": self.type, "thinking": self.thinking, "signature": self.signature}

    response = SimpleNamespace(
        content=[
            FakeThinking(),
            SimpleNamespace(type="text", text="hi"),
            SimpleNamespace(type="tool_use", id="t1", name="search", input={"q": "x"}),
        ],
        stop_reason="tool_use",
    )
    turn = turn_from_anthropic(response)
    assert turn.text == "hi"
    assert turn.tool_calls == [ToolCall(id="t1", name="search", arguments={"q": "x"})]
    assert turn.stop_reason == "tool_use"
    # thinking blocks are preserved for the next request's round-trip
    assert turn.provider_extra == [{"type": "thinking", "thinking": "deep", "signature": "s"}]


def test_anthropic_turn_stop_reason_mapping() -> None:
    for api_reason, expected in [
        ("end_turn", "end_turn"),
        ("max_tokens", "max_output_tokens"),
        (None, "end_turn"),
    ]:
        response = SimpleNamespace(content=[], stop_reason=api_reason)
        assert turn_from_anthropic(response).stop_reason == expected


# ---------------------------------------------------------------------------
# OpenAI
# ---------------------------------------------------------------------------


def test_openai_user_plain_text_stays_string() -> None:
    out = messages_to_openai("sys", [Message.user("hi")])
    assert out == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]


def test_openai_image_becomes_data_url() -> None:
    msg = Message.user("look", images=[ImageBlock(data_b64="abc", media_type="image/png")])
    out = messages_to_openai("sys", [msg])
    assert out[1]["content"] == [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
    ]


def test_openai_refuses_video_and_audio_loudly() -> None:
    # the OpenAI-style wire (and Ollama, which rides the same mapper)
    # carries text and images only — a block it can't carry raises here,
    # before any network call, so user media is never silently dropped
    video = Message.user("watch", videos=[VideoBlock(data_b64="abc", media_type="video/mp4")])
    with pytest.raises(ProviderError, match="openai wire"):
        messages_to_openai("sys", [video])
    audio = Message.user("listen", audio=[AudioBlock(data_b64="abc", media_type="audio/ogg")])
    with pytest.raises(ProviderError, match="openai wire"):
        messages_to_openai("sys", [audio])


def test_openai_assistant_tool_calls_serialize_arguments() -> None:
    msg = Message.assistant(tool_calls=[ToolCall(id="c1", name="f", arguments={"a": 1})])
    out = messages_to_openai("sys", [msg])
    entry = out[1]
    assert entry["role"] == "assistant"
    assert entry["content"] is None
    assert entry["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "f", "arguments": '{"a": 1}'}}
    ]


def test_openai_tool_result_shape() -> None:
    msg = Message.tool_results([ToolResult(tool_call_id="c1", name="f", content="res")])
    out = messages_to_openai("sys", [msg])
    assert out[1] == {"role": "tool", "tool_call_id": "c1", "content": "res"}


def test_openai_tools_shape() -> None:
    spec = WireSpec(name="f", description="d", input_schema={"type": "object"})
    assert tools_to_openai([spec]) == [
        {
            "type": "function",
            "function": {"name": "f", "description": "d", "parameters": {"type": "object"}},
        }
    ]


def test_openai_turn_parsing_tolerates_bad_arguments() -> None:
    good = SimpleNamespace(
        content="hi there",
        tool_calls=[
            SimpleNamespace(id="c1", function=SimpleNamespace(name="f", arguments='{"a": 1}')),
            SimpleNamespace(id="c2", function=SimpleNamespace(name="g", arguments="not json")),
        ],
    )
    response = SimpleNamespace(choices=[SimpleNamespace(message=good, finish_reason="tool_calls")])
    turn = turn_from_openai(response)
    assert turn.text == "hi there"
    assert turn.tool_calls[0] == ToolCall(id="c1", name="f", arguments={"a": 1})
    assert turn.tool_calls[1] == ToolCall(id="c2", name="g", arguments={})
    assert turn.stop_reason == "tool_use"


def test_openai_turn_without_choices_raises() -> None:
    with pytest.raises(ProviderError):
        turn_from_openai(SimpleNamespace(choices=[]))


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------


def test_gemini_user_text_and_image() -> None:
    msg = Message.user("hello", images=[ImageBlock(data_b64="abc", media_type="image/png")])
    out = messages_to_gemini([msg])
    assert out == [
        {
            "role": "user",
            "parts": [
                {"text": "hello"},
                {"inline_data": {"mime_type": "image/png", "data": "abc"}},
            ],
        }
    ]


def test_gemini_carries_video_and_audio_inline() -> None:
    # gemini's wire carries video and audio in the same inline shape as
    # images — so those media travel to it directly, no frames needed
    video = Message.user("watch", videos=[VideoBlock(data_b64="abc", media_type="video/mp4")])
    audio = Message.user("listen", audio=[AudioBlock(data_b64="xyz", media_type="audio/ogg")])
    out = messages_to_gemini([video, audio])
    assert out[0]["parts"][1]["inline_data"] == {"mime_type": "video/mp4", "data": "abc"}
    assert out[1]["parts"][1]["inline_data"] == {"mime_type": "audio/ogg", "data": "xyz"}


def test_gemini_assistant_function_call() -> None:
    msg = Message.assistant(tool_calls=[ToolCall(id="x", name="search", arguments={"q": "a"})])
    out = messages_to_gemini([msg])
    assert out == [
        {"role": "model", "parts": [{"function_call": {"name": "search", "args": {"q": "a"}}}]}
    ]


def test_gemini_function_response_pairs_by_name() -> None:
    msg = Message.tool_results(
        [ToolResult(tool_call_id="whatever", name="search", content="found it")]
    )
    out = messages_to_gemini([msg])
    assert out == [
        {
            "role": "user",
            "parts": [
                {"function_response": {"name": "search", "response": {"result": "found it"}}}
            ],
        }
    ]


def test_gemini_schema_uppercases_type_names() -> None:
    schema = {
        "type": "object",
        "properties": {
            "q": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["q"],
    }
    out = _schema_to_gemini(schema)
    assert out["type"] == "OBJECT"
    assert out["properties"]["q"]["type"] == "STRING"
    assert out["properties"]["tags"]["type"] == "ARRAY"
    assert out["properties"]["tags"]["items"]["type"] == "STRING"
    assert out["required"] == ["q"]


def test_gemini_schema_strips_what_the_sdk_forbids() -> None:
    # Some MCP tools ship draft-07 schemas — $schema, $ref and friends make
    # the genai SDK's Schema model reject the whole request
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "q": {"type": "string"},
            "meta": {"$ref": "#/$defs/Meta"},
        },
        "$defs": {"Meta": {"type": "object"}},
    }
    out = _schema_to_gemini(schema)
    assert "$schema" not in out
    assert "additionalProperties" not in out
    assert "$defs" not in out
    assert out["properties"]["q"]["type"] == "STRING"  # property names survive
    assert out["properties"]["meta"] == {}  # a $ref degrades, never crashes


def test_gemini_schema_never_rewrites_payload_values() -> None:
    # default/enum/example hold literals, not subschemas — a "type" key in a
    # default must not get uppercased like a schema keyword
    schema = {
        "type": "object",
        "properties": {
            "cfg": {"type": "object", "default": {"type": "text", "value": ""}},
            "mode": {"type": "string", "enum": ["a", "b"], "example": "a"},
        },
    }
    out = _schema_to_gemini(schema)
    assert out["properties"]["cfg"]["default"] == {"type": "text", "value": ""}
    assert out["properties"]["mode"]["enum"] == ["a", "b"]
    assert out["properties"]["mode"]["example"] == "a"


def test_gemini_tools_shape() -> None:
    spec = WireSpec(name="f", description="d", input_schema={"type": "object"})
    assert tools_to_gemini([spec]) == [
        {
            "function_declarations": [
                {"name": "f", "description": "d", "parameters": {"type": "OBJECT"}}
            ]
        }
    ]


def test_gemini_reminder_declaration_preserves_open_arguments_in_sdk_config() -> None:
    from google.genai.types import GenerateContentConfig

    from aether.agent.tools import register_native_tools
    from aether.connectors.registry import ToolRegistry
    from aether.vault.keyed_work import ALERT_ACTION_TOOLS

    registry = ToolRegistry(local_tools=ALERT_ACTION_TOOLS)
    stub = object()
    register_native_tools(
        registry=registry,
        events=None,
        entities=None,
        approvals=stub,
        scheduler=stub,
        surfaces=stub,
        capture_box=stub,
        alerts=stub,
    )
    tools = tools_to_gemini(registry.local_schemas())
    config = GenerateContentConfig(tools=tools)
    declarations = {item.name: item for item in config.tools[0].function_declarations}
    reminder = declarations["alerts__create"]
    action = reminder.parameters_json_schema["properties"]["action"]
    assert action["properties"]["params"]["type"] == "object"
    assert reminder.parameters is None
    assert declarations["alerts__list"].parameters is not None


def test_gemini_turn_parsing_synthesizes_ids() -> None:
    part_text = SimpleNamespace(text="hello", function_call=None)
    part_call = SimpleNamespace(
        text=None,
        function_call=SimpleNamespace(name="search", args={"q": "x"}),
    )
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=[part_text, part_call]),
        finish_reason="STOP",
    )
    turn = turn_from_gemini(SimpleNamespace(candidates=[candidate]))
    assert turn.text == "hello"
    assert turn.tool_calls == [ToolCall(id="gemini_1", name="search", arguments={"q": "x"})]
    assert turn.stop_reason == "tool_use"
    assert turn.provider_extra is None  # nothing signed -> nothing round-tripped


def test_gemini_turn_captures_thought_signatures() -> None:
    # Gemini 3 signs function calls; with parallel calls only the first
    # part carries the signature, and the rest echo back bare.
    part_signed = SimpleNamespace(
        text=None,
        function_call=SimpleNamespace(name="f", args={"a": 1}),
        thought_signature="sig-abc",
    )
    part_bare = SimpleNamespace(
        text=None,
        function_call=SimpleNamespace(name="g", args={}),
        thought_signature=None,
    )
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=[part_signed, part_bare]),
        finish_reason="STOP",
    )
    turn = turn_from_gemini(SimpleNamespace(candidates=[candidate]))
    assert [c.id for c in turn.tool_calls] == ["gemini_0", "gemini_1"]
    assert turn.provider_extra == {"gemini_0": "sig-abc"}


def test_gemini_function_call_parts_replay_their_signatures() -> None:
    msg = Message.assistant(
        "checking",
        [
            ToolCall(id="gemini_0", name="f", arguments={"a": 1}),
            ToolCall(id="gemini_1", name="g", arguments={}),
        ],
        provider_extra={"gemini_0": "sig-abc"},
    )
    out = messages_to_gemini([msg])
    assert out[0]["parts"] == [
        {"text": "checking"},
        {"function_call": {"name": "f", "args": {"a": 1}}, "thought_signature": "sig-abc"},
        {"function_call": {"name": "g", "args": {}}},
    ]


def test_gemini_signature_survives_the_tool_loop_round_trip() -> None:
    # run_tool_loop's exact wiring: parse a response, replay it as
    # Message.assistant(turn.text, turn.tool_calls, turn.provider_extra) —
    # the signature must come back on the function-call part or the next
    # request 400s ("missing a thought_signature").
    candidate = SimpleNamespace(
        content=SimpleNamespace(
            parts=[
                SimpleNamespace(
                    text=None,
                    function_call=SimpleNamespace(name="memory_search", args={"query": "bob"}),
                    thought_signature="sig-xyz",
                )
            ]
        ),
        finish_reason="STOP",
    )
    turn = turn_from_gemini(SimpleNamespace(candidates=[candidate]))
    history = [Message.assistant(turn.text, turn.tool_calls, turn.provider_extra)]

    parts = messages_to_gemini(history)[0]["parts"]
    assert parts == [
        {
            "function_call": {"name": "memory_search", "args": {"query": "bob"}},
            "thought_signature": "sig-xyz",
        }
    ]


def test_gemini_turn_max_tokens_and_no_candidates() -> None:
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=[]), finish_reason="FinishReason.MAX_TOKENS"
    )
    turn = turn_from_gemini(SimpleNamespace(candidates=[candidate]))
    assert turn.text == ""
    assert turn.stop_reason == "max_output_tokens"

    with pytest.raises(ProviderError):
        turn_from_gemini(SimpleNamespace(candidates=[]))


@pytest.mark.parametrize(
    ("feedback", "kind"),
    [({}, "response_empty"), ({"blockReason": "SAFETY"}, "response_blocked")],
)
def test_gemini_success_response_without_candidates_has_a_safe_category(feedback, kind):
    from google.genai.types import GenerateContentResponse

    response = GenerateContentResponse.model_validate({"promptFeedback": feedback})
    with pytest.raises(ProviderError) as exc:
        turn_from_gemini(response)

    assert classify_provider_failure(exc.value).kind == kind


# ---------------------------------------------------------------------------
# The Groq request body: no token cap on the wire
# ---------------------------------------------------------------------------


class _StubOpenAIClient:
    """The one shape the adapter reaches for: chat.completions.create."""

    def __init__(self) -> None:
        self.kwargs: dict | None = None

    @property
    def chat(self) -> "_StubOpenAIClient":
        return self

    @property
    def completions(self) -> "_StubOpenAIClient":
        return self

    async def create(self, **kwargs: object) -> SimpleNamespace:
        self.kwargs = kwargs
        message = SimpleNamespace(content="ok", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])


async def test_groq_sends_no_token_cap() -> None:
    # Groq counts the requested maximum against the tokens-per-minute
    # budget, so the adapter caps nothing and lets the model's own
    # ceiling apply
    client = _StubOpenAIClient()
    provider = GroqProvider(client, "llama-3.3-70b-versatile")
    await provider.complete("sys", [Message.user("hi")], [])
    assert client.kwargs is not None
    assert "max_tokens" not in client.kwargs
    assert "max_completion_tokens" not in client.kwargs


async def test_openai_still_sends_its_token_cap() -> None:
    client = _StubOpenAIClient()
    provider = OpenAIProvider(client, "gpt-4o", 16000)
    await provider.complete("sys", [Message.user("hi")], [])
    assert client.kwargs is not None
    assert client.kwargs["max_completion_tokens"] == 16000


async def test_openai_responses_preserves_reasoning_and_tool_results() -> None:
    requests = []
    reasoning = {
        "type": "reasoning",
        "id": "rs_one",
        "encrypted_content": "sealed",
        "summary": [{"type": "summary_text", "text": "I'll look this up."}],
    }
    call = {
        "type": "function_call",
        "id": "fc_one",
        "call_id": "call_one",
        "name": "lookup",
        "arguments": "{}",
    }

    async def create(**kwargs):
        requests.append(kwargs)
        return SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="reasoning",
                    summary=[SimpleNamespace(**reasoning["summary"][0])],
                    model_dump=lambda **_: reasoning,
                ),
                SimpleNamespace(**call, model_dump=lambda **_: call),
            ]
            if len(requests) == 1
            else [],
            output_text="" if len(requests) == 1 else "Answer",
            usage=None,
        )

    provider = OpenAIProvider(SimpleNamespace(responses=SimpleNamespace(create=create)), "gpt-5.6")
    history = [Message.user("Question")]
    first = await provider.complete("sys", history, [WireSpec("lookup", "Look up a record")])
    assert first.thinking == "I'll look this up."
    assert first.thinking_is_summary
    assert requests[0]["reasoning"] == {"summary": "auto"}
    assert requests[0]["store"] is False
    assert requests[0]["max_output_tokens"] == 16000
    history += [
        Message.assistant(first.text, first.tool_calls, first.provider_extra),
        Message.tool_results([ToolResult("call_one", "lookup", "Found")]),
    ]
    assert (await provider.complete("sys", history, [])).text == "Answer"
    assert requests[1]["input"][-3:] == [
        reasoning,
        call,
        {"type": "function_call_output", "call_id": "call_one", "output": "Found"},
    ]


@pytest.mark.parametrize(
    ("provider", "field"),
    [("groq", "reasoning"), ("nvidia", "reasoning_content"), ("ollama", "reasoning")],
)
def test_compatible_thinking_is_separate_from_answer(provider, field) -> None:
    message = SimpleNamespace(content="Answer", **{field: "Thinking text"})
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    turn = turn_from_openai(response, provider=provider)
    assert turn.text == "Answer"
    assert turn.thinking == "Thinking text"


def test_gemini_and_anthropic_keep_thinking_separate() -> None:
    gemini = turn_from_gemini(
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            SimpleNamespace(text="Summary", thought=True),
                            SimpleNamespace(text="Answer"),
                        ]
                    )
                )
            ]
        )
    )
    assert (gemini.text, gemini.thinking, gemini.thinking_is_summary) == ("Answer", "Summary", True)
    claude = turn_from_anthropic(
        SimpleNamespace(
            content=[
                SimpleNamespace(type="thinking", thinking="Summary"),
                SimpleNamespace(type="redacted_thinking", data="hidden"),
                SimpleNamespace(type="text", text="Answer"),
            ]
        )
    )
    assert (claude.text, claude.thinking, claude.thinking_is_summary) == ("Answer", "Summary", True)
    assert len(claude.provider_extra) == 2


# ---------------------------------------------------------------------------
# Usage and prompt caching
# ---------------------------------------------------------------------------


def test_anthropic_usage_is_read_including_cache_numbers() -> None:
    response = SimpleNamespace(
        content=[],
        stop_reason="end_turn",
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            cache_read_input_tokens=80,
            cache_creation_input_tokens=10,
        ),
    )
    turn = turn_from_anthropic(response)
    assert turn.usage == Usage(
        input_tokens=100,
        output_tokens=20,
        cache_read_tokens=80,
        cache_write_tokens=10,
    )


def test_openai_usage_is_read_including_cached_tokens() -> None:
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=[]))],
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            prompt_tokens_details=SimpleNamespace(cached_tokens=64),
        ),
    )
    turn = turn_from_openai(response)
    assert turn.usage == Usage(input_tokens=100, output_tokens=20, cache_read_tokens=64)


def test_gemini_usage_is_read_including_cached_content() -> None:
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=[SimpleNamespace(text="hi", function_call=None)]),
        finish_reason="STOP",
    )
    response = SimpleNamespace(
        candidates=[candidate],
        usage_metadata=SimpleNamespace(
            prompt_token_count=100,
            candidates_token_count=20,
            cached_content_token_count=64,
        ),
    )
    turn = turn_from_gemini(response)
    assert turn.usage == Usage(input_tokens=100, output_tokens=20, cache_read_tokens=64)


def test_missing_usage_reads_as_zero_not_a_crash() -> None:
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=[]))],
        usage=None,
    )
    assert turn_from_openai(response).usage == Usage()


async def test_anthropic_sends_system_as_a_cache_breakpoint() -> None:
    class FakeMessages:
        def __init__(self) -> None:
            self.kwargs: dict = {}

        async def create(self, **kwargs):
            self.kwargs = kwargs
            return SimpleNamespace(content=[], stop_reason="end_turn", usage=None)

    class FakeClient:
        def __init__(self) -> None:
            self.messages = FakeMessages()

    client = FakeClient()
    provider = AnthropicProvider(client, "claude-sonnet-5")
    await provider.complete("a stable prefix", [Message.user("hi")], [])

    assert client.messages.kwargs["system"] == [
        {"type": "text", "text": "a stable prefix", "cache_control": {"type": "ephemeral"}}
    ]


async def test_nvidia_never_sends_a_prompt_cache_key() -> None:
    class FakeCompletions:
        def __init__(self) -> None:
            self.kwargs: dict = {}

        async def create(self, **kwargs):
            self.kwargs = kwargs
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=[]))],
                usage=None,
            )

    class FakeClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=FakeCompletions())

    client = FakeClient()
    provider = NvidiaProvider(client, "nvidia/model")
    await provider.complete("system", [Message.user("hi")], [])

    assert "prompt_cache_key" not in client.chat.completions.kwargs
