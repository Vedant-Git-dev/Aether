"""Provider resolution and synthetic wire contracts."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from anthropic.types import Message as ClaudeMessage
from google.genai.types import GenerateContentResponse
from openai.types.chat import ChatCompletion

from aether.config import TOOL_ROUTES, LLMConfig, Settings
from aether.llm.agent import run_tool_loop
from aether.llm.anthropic_provider import AnthropicProvider
from aether.llm.base import Provider, ProviderError
from aether.llm.gemini_provider import GeminiProvider
from aether.llm.groq_provider import GroqProvider
from aether.llm.nvidia_provider import NvidiaProvider
from aether.llm.ollama_provider import OllamaProvider
from aether.llm.openai_provider import OpenAIProvider
from aether.llm.registry import ProviderRegistry, settings_with_resolved_keys
from aether.llm.types import Message, ToolResult, WireSpec, with_plain_param


def _settings(**kwargs) -> Settings:
    # a developer's real .env and shell stay out of the test: pydantic
    # reads os.environ even with the file off, and a key exported there
    # would make the "missing key" cases pass or fail by machine
    values = {
        "anthropic_api_key": "",
        "openai_api_key": "",
        "gemini_api_key": "",
        "nvidia_api_key": "",
        "groq_api_key": "",
    }
    values.update(kwargs)
    return Settings.without_env_file(**values)


class _Resolver:
    """The resolver's one shape boot needs: a name in, a value or None out."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self._values = values or {}

    async def resolve(self, name: str) -> str | None:
        return self._values.get(name)


async def test_pasted_provider_key_builds_the_provider_at_boot() -> None:
    # a key pasted in the panel lives encrypted in the store, not in .env;
    # boot asks the resolver so the dropdown and the chat wire agree. The
    # model value is exactly what the picker saves: provider/id.
    settings = await settings_with_resolved_keys(
        _settings(), _Resolver({"NVIDIA_API_KEY": "nvapi-pasted"})
    )
    registry = ProviderRegistry.from_config(
        settings,
        LLMConfig(provider="anthropic", model="nvidia/meta/llama-3.1-405b-instruct"),
    )
    provider = registry.for_role("reasoning")
    assert isinstance(provider, NvidiaProvider)
    assert provider.model == "meta/llama-3.1-405b-instruct"


async def test_a_key_absent_from_the_store_keeps_the_boot_value() -> None:
    # the resolver only fills what it knows — an .env key still builds
    settings = await settings_with_resolved_keys(_settings(nvidia_api_key="from-env"), _Resolver())
    assert settings.nvidia_api_key == "from-env"


async def test_a_pasted_groq_key_counts_like_an_env_one() -> None:
    settings = await settings_with_resolved_keys(
        _settings(), _Resolver({"GROQ_API_KEY": "gsk-pasted"})
    )
    assert settings.groq_api_key == "gsk-pasted"


def test_registry_builds_each_configured_provider() -> None:
    cases = [
        ("anthropic", AnthropicProvider, {"anthropic_api_key": "sk-test"}),
        ("openai", OpenAIProvider, {"openai_api_key": "sk-test"}),
        ("gemini", GeminiProvider, {"gemini_api_key": "test"}),
        ("ollama", OllamaProvider, {}),
        ("nvidia", NvidiaProvider, {"nvidia_api_key": "nvapi-test"}),
        ("groq", GroqProvider, {"groq_api_key": "gsk-test"}),
    ]
    for provider_name, cls, settings_kwargs in cases:
        registry = ProviderRegistry.from_config(
            _settings(**settings_kwargs),
            LLMConfig(provider=provider_name, model="m1"),
        )
        provider = registry.for_role("reasoning")
        assert isinstance(provider, cls)
        assert provider.name == provider_name
        assert provider.model == "m1"


def test_missing_api_key_error_names_the_variable() -> None:
    for provider_name, env_var in [
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("openai", "OPENAI_API_KEY"),
        ("gemini", "GEMINI_API_KEY"),
        ("nvidia", "NVIDIA_API_KEY"),
        ("groq", "GROQ_API_KEY"),
    ]:
        with pytest.raises(ProviderError, match=env_var):
            ProviderRegistry.from_config(_settings(), LLMConfig(provider=provider_name))


def test_unknown_provider_name_raises() -> None:
    with pytest.raises(ProviderError, match="unknown provider"):
        # model_construct bypasses pydantic validation to exercise the
        # registry's own guard against an unvalidated config — a bare id
        # falls to the global provider, whose name is then the bad word
        bad = LLMConfig.model_construct(provider="nope", model="m")
        ProviderRegistry.from_config(_settings(), bad)


def test_salience_role_uses_override_model() -> None:
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k"),
        LLMConfig(
            provider="anthropic", model="claude-opus-5", salience_model="claude-haiku-4-5-20251001"
        ),
    )
    assert registry.for_role("reasoning").model == "claude-opus-5"
    assert registry.for_role("salience").model == "claude-haiku-4-5-20251001"


def test_salience_role_defaults_to_reasoning_provider() -> None:
    registry = ProviderRegistry.from_config(_settings(anthropic_api_key="k"), LLMConfig())
    assert registry.for_role("salience") is registry.for_role("reasoning")


def test_salience_role_off_means_no_first_pass() -> None:
    # "off" is the honest stop: no model skims at all — not the main
    # model either — while the main model keeps thinking
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k"),
        LLMConfig(provider="anthropic", model="claude-opus-5", salience_model="off"),
    )
    assert registry.for_role("salience") is None
    assert registry.for_role("reasoning") is not None


def test_perception_roles_are_off_by_default() -> None:
    # The tri-state knobs default to None — every medium is off until the
    # user turns one on, whatever the provider can do.
    registry = ProviderRegistry.from_config(_settings(anthropic_api_key="k"), LLMConfig())
    assert registry.for_role("reasoning") is not None
    assert registry.for_role("image") is None
    assert registry.for_role("audio") is None
    assert registry.for_role("video") is None


def test_base_knob_routes_a_medium_to_the_main_model() -> None:
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k"),
        LLMConfig(image_model="base", audio_model="base", video_model="base"),
    )
    assert registry.for_role("image") is registry.for_role("reasoning")
    assert registry.for_role("audio") is registry.for_role("reasoning")
    assert registry.for_role("video") is registry.for_role("reasoning")


def test_explicit_knob_builds_its_own_provider() -> None:
    # A specific model is a deliberate choice — its own provider instance,
    # whether or not the base model could ever do the job.
    explicit = ProviderRegistry.from_config(
        _settings(ollama_base_url="http://localhost:11434/v1"),
        LLMConfig(provider="ollama", model="llama3.3", image_model="qwen2.5vl:7b"),
    )
    image = explicit.for_role("image")
    assert image is not None
    assert image is not explicit.for_role("reasoning")
    assert image.model == "qwen2.5vl:7b"
    assert image.supports_vision is True


def test_the_image_knob_declares_a_local_models_vision() -> None:
    # no per-provider flag: routing image_model to "base" is the user
    # saying their main local model reads images; leaving it empty keeps
    # the main model text-only
    seeing = ProviderRegistry.from_config(
        _settings(),
        LLMConfig(provider="ollama", model="llava", image_model="base"),
    )
    assert seeing.for_role("image") is seeing.for_role("reasoning")
    assert seeing.for_role("image").supports_vision is True
    text_only = ProviderRegistry.from_config(
        _settings(), LLMConfig(provider="ollama", model="llama3.3")
    )
    assert text_only.for_role("reasoning").supports_vision is False


def test_hosted_providers_see_without_any_capability_declaration() -> None:
    # hosted providers are inherently vision-capable; the knob only
    # routes the medium, it never has to declare the capability
    registry = ProviderRegistry.from_config(
        _settings(gemini_api_key="test"),
        LLMConfig(
            provider="gemini",
            model="gemini-3.1-flash-lite",
            image_model="base",
            audio_model="base",
            video_model="base",
        ),
    )
    for role in ("image", "audio", "video"):
        assert registry.for_role(role) is registry.for_role("reasoning")
    assert registry.for_role("image").supports_vision is True


def test_nvidia_ids_with_a_vendor_slash_route_through_the_global_provider() -> None:
    # NIM ids carry their own slash ("meta/llama-…"); under
    # llm.provider nvidia the whole value is the id, not a prefix
    registry = ProviderRegistry.from_config(
        _settings(nvidia_api_key="nvapi-test"),
        LLMConfig(provider="nvidia", model="meta/llama-3.1-405b-instruct"),
    )
    reasoning = registry.for_role("reasoning")
    assert isinstance(reasoning, NvidiaProvider)
    assert reasoning.model == "meta/llama-3.1-405b-instruct"


def test_a_prefixed_nvidia_model_keeps_its_vendor_slash() -> None:
    registry = ProviderRegistry.from_config(
        _settings(nvidia_api_key="nvapi-test", anthropic_api_key="k"),
        LLMConfig(provider="anthropic", model="nvidia/meta/llama-3.1-405b-instruct"),
    )
    reasoning = registry.for_role("reasoning")
    assert isinstance(reasoning, NvidiaProvider)
    assert reasoning.model == "meta/llama-3.1-405b-instruct"


def test_the_image_knob_declares_a_nim_models_vision() -> None:
    # NIM hosts both text-only and vision models behind one key; the image
    # field is the one place the choice lives
    seeing = ProviderRegistry.from_config(
        _settings(nvidia_api_key="nvapi-test"),
        LLMConfig(
            provider="nvidia",
            model="meta/llama-3.2-90b-vision-instruct",
            image_model="base",
        ),
    )
    assert seeing.for_role("image") is seeing.for_role("reasoning")
    assert seeing.for_role("image").supports_vision is True
    text_only = ProviderRegistry.from_config(
        _settings(nvidia_api_key="nvapi-test"),
        LLMConfig(provider="nvidia", model="meta/llama-3.1-405b-instruct"),
    )
    assert text_only.for_role("reasoning").supports_vision is False


def test_a_prefixed_nvidia_image_model_is_trusted_to_see() -> None:
    registry = ProviderRegistry.from_config(
        _settings(nvidia_api_key="nvapi-test"),
        LLMConfig(
            provider="nvidia",
            model="meta/llama-3.1-405b-instruct",
            image_model="nvidia/meta/llama-3.2-90b-vision-instruct",
        ),
    )
    image = registry.for_role("image")
    assert image is not None
    assert image is not registry.for_role("reasoning")
    assert image.model == "meta/llama-3.2-90b-vision-instruct"
    assert image.supports_vision is True


def test_groq_ids_with_a_vendor_slash_route_through_the_global_provider() -> None:
    # Groq ids carry their own slash ("meta-llama/..."); under
    # llm.provider groq the whole value is the id, not a prefix
    registry = ProviderRegistry.from_config(
        _settings(groq_api_key="gsk-test"),
        LLMConfig(provider="groq", model="meta-llama/llama-4-scout-17b-16e-instruct"),
    )
    reasoning = registry.for_role("reasoning")
    assert isinstance(reasoning, GroqProvider)
    assert reasoning.model == "meta-llama/llama-4-scout-17b-16e-instruct"


def test_the_image_knob_declares_a_groq_models_vision() -> None:
    # Groq hosts both text-only and vision models behind one key; the image
    # field is the one place the choice lives
    seeing = ProviderRegistry.from_config(
        _settings(groq_api_key="gsk-test"),
        LLMConfig(
            provider="groq",
            model="meta-llama/llama-4-scout-17b-16e-instruct",
            image_model="base",
        ),
    )
    assert seeing.for_role("image") is seeing.for_role("reasoning")
    assert seeing.for_role("image").supports_vision is True
    text_only = ProviderRegistry.from_config(
        _settings(groq_api_key="gsk-test"),
        LLMConfig(provider="groq", model="llama-3.3-70b-versatile"),
    )
    assert text_only.for_role("reasoning").supports_vision is False


def test_unknown_role_falls_back_to_reasoning() -> None:
    registry = ProviderRegistry.from_config(_settings(anthropic_api_key="k"), LLMConfig())
    assert registry.for_role("nonexistent-role") is registry.for_role("reasoning")


# -- provider-prefixed model values: the dropdown's stored form --------------
# "provider/model", split on the first slash — the rest is the id that
# provider's API answers to, so an id may itself contain slashes.


def test_a_prefixed_main_model_routes_to_its_own_provider() -> None:
    # the global provider says anthropic, but the picked model says gemini
    # — the model's own prefix wins
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k", gemini_api_key="g"),
        LLMConfig(provider="anthropic", model="gemini/gemini-2.5-flash"),
    )
    reasoning = registry.for_role("reasoning")
    assert isinstance(reasoning, GeminiProvider)
    assert reasoning.model == "gemini-2.5-flash"


def test_the_first_slash_is_the_split_openai_submodel() -> None:
    registry = ProviderRegistry.from_config(
        _settings(openai_api_key="sk-test"),
        LLMConfig(provider="openai", model="openai/gpt/gpt-5.6"),
    )
    reasoning = registry.for_role("reasoning")
    assert isinstance(reasoning, OpenAIProvider)
    assert reasoning.model == "gpt/gpt-5.6"  # the id keeps its own slash


def test_a_prefixed_perception_knob_builds_that_provider() -> None:
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k", gemini_api_key="g"),
        LLMConfig(
            provider="anthropic", model="claude-opus-5", image_model="gemini/gemini-2.5-flash"
        ),
    )
    image = registry.for_role("image")
    assert isinstance(image, GeminiProvider)
    assert image.model == "gemini-2.5-flash"


def test_a_prefixed_knob_ignores_the_global_provider() -> None:
    # the global provider has no say in a value that carries its own —
    # even when the two disagree, the prefix is the routing truth
    registry = ProviderRegistry.from_config(
        _settings(openai_api_key="sk-test", ollama_base_url="http://localhost:11434/v1"),
        LLMConfig(provider="openai", model="gpt-5.6", image_model="ollama/qwen2.5vl:7b"),
    )
    image = registry.for_role("image")
    assert isinstance(image, OllamaProvider)
    assert image.model == "qwen2.5vl:7b"
    assert image.supports_vision is True  # a deliberate choice sees


def test_unknown_prefixed_provider_raises_plainly() -> None:
    with pytest.raises(ProviderError, match="unknown provider in model name"):
        ProviderRegistry.from_config(
            _settings(anthropic_api_key="k"),
            LLMConfig(provider="anthropic", model="nope/m1"),
        )


def test_an_odd_prefixed_value_raises_plainly() -> None:
    with pytest.raises(ProviderError, match="odd model name"):
        ProviderRegistry.from_config(
            _settings(anthropic_api_key="k"),
            LLMConfig(provider="anthropic", model="gemini/"),
        )


# -- the sentinel words: off and default, beside the legacy base ------------


def test_off_knob_leaves_the_medium_unseen() -> None:
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k"),
        LLMConfig(image_model="off", audio_model="off", video_model="off"),
    )
    assert registry.for_role("image") is None
    assert registry.for_role("audio") is None
    assert registry.for_role("video") is None


def test_default_knob_routes_a_medium_to_the_main_model() -> None:
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k"),
        LLMConfig(image_model="default", audio_model="default", video_model="default"),
    )
    assert registry.for_role("image") is registry.for_role("reasoning")
    assert registry.for_role("audio") is registry.for_role("reasoning")
    assert registry.for_role("video") is registry.for_role("reasoning")


def test_default_salience_is_the_main_model_not_its_own_provider() -> None:
    # "default" resolves to the main model when providers are built, never
    # at save time — and never as a model literally named "default"
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k"),
        LLMConfig(model="claude-opus-5", salience_model="default"),
    )
    assert registry.for_role("salience") is registry.for_role("reasoning")
    assert registry.for_role("salience").model == "claude-opus-5"


def test_bare_ids_still_route_through_the_global_provider() -> None:
    # the legacy spelling: an id with no prefix belongs to llm.provider
    registry = ProviderRegistry.from_config(
        _settings(anthropic_api_key="k"),
        LLMConfig(provider="anthropic", model="claude-opus-5", image_model="claude-haiku-4-5"),
    )
    assert isinstance(registry.for_role("reasoning"), AnthropicProvider)
    assert registry.for_role("image").model == "claude-haiku-4-5"


def test_a_prefixed_local_main_model_is_text_only_until_the_knob_says_otherwise() -> None:
    # capability follows the model the main value actually routes to, and
    # the image knob is the only declaration
    settings = _settings(anthropic_api_key="k", ollama_base_url="http://localhost:11434/v1")
    text_only = ProviderRegistry.from_config(
        settings, LLMConfig(provider="anthropic", model="ollama/llava")
    )
    assert text_only.for_role("reasoning").supports_vision is False
    seeing = ProviderRegistry.from_config(
        settings,
        LLMConfig(provider="anthropic", model="ollama/llava", image_model="base"),
    )
    assert seeing.for_role("reasoning").supports_vision is True
    # hosted models are inherently capable, with or without the knob
    hosted = ProviderRegistry.from_config(
        settings, LLMConfig(provider="anthropic", model="claude-opus-5")
    )
    assert hosted.for_role("reasoning").supports_vision is True


def test_registry_providers_satisfy_protocol() -> None:
    registry = ProviderRegistry.from_config(_settings(anthropic_api_key="k"), LLMConfig())
    assert isinstance(registry.for_role("reasoning"), Provider)


_ROUTES = [
    AnthropicProvider,
    GeminiProvider,
    OpenAIProvider,
    GroqProvider,
    NvidiaProvider,
    OllamaProvider,
]


def _endpoint(adapter, replies):
    send = AsyncMock(side_effect=replies)
    client = NS(
        base_url="https://fixture.invalid",
        messages=NS(create=send),
        aio=NS(models=NS(generate_content=send)),
        chat=NS(completions=NS(create=send)),
    )
    return adapter(client, "fixture-v1"), send


def _reply(adapter, calls=(), *, invalid=False):
    text = "" if calls else "done"
    if adapter is GeminiProvider:
        parts = [
            {"thought": True, "text": "private", "thought_signature": b"signed"},
            *({"function_call": {"id": i, "name": n, "args": a}} for i, n, a in calls),
            {"text": text},
        ]
        return GenerateContentResponse(
            candidates=[
                {
                    "content": {"parts": parts},
                    "finish_reason": "MALFORMED_FUNCTION_CALL" if invalid else "STOP",
                }
            ]
        )
    if adapter is AnthropicProvider:
        content = [
            {"type": "text", "text": text},
            {"type": "thinking", "thinking": "private", "signature": "signed"},
            *({"type": "tool_use", "id": i, "name": n, "input": a} for i, n, a in calls),
        ]
        return ClaudeMessage(
            id="fixture",
            type="message",
            role="assistant",
            model="fixture-v1",
            usage={"input_tokens": 1, "output_tokens": 1},
            content=content,
            stop_reason="max_tokens" if invalid else "tool_use" if calls else "end_turn",
        )
    message = {
        "role": "assistant",
        "content": text,
        "tool_calls": [
            {
                "type": "function",
                "id": i,
                "function": {"name": n, "arguments": json.dumps(a, ensure_ascii=False)},
            }
            for i, n, a in calls
        ],
    }
    return ChatCompletion(
        id="fixture",
        created=0,
        object="chat.completion",
        model="fixture-v1",
        choices=[
            {
                "index": 0,
                "message": message,
                "finish_reason": "length" if invalid else "tool_calls" if calls else "stop",
            }
        ],
    )


def _schemas(kwargs):
    if "config" in kwargs:
        return {
            d.name: d.parameters_json_schema
            for d in kwargs["config"].tools[0].function_declarations
        }
    return {
        t["name"]: t["input_schema"] if "input_schema" in t else t["parameters"]
        for entry in kwargs["tools"]
        for t in [entry.get("function", entry)]
    }


@pytest.mark.parametrize("adapter", _ROUTES)
async def test_projection_round_trip(adapter):
    from aether.llm import registry

    values = {"count": 0, "flag": False, "items": ["東京"], "map": {"type": "é", "a.b": "值"}}
    schema = with_plain_param(
        {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "minimum": 0},
                "flag": {"type": "boolean"},
                "items": {"type": "array", "items": {"type": "string"}},
                "map": {"type": "object", "additionalProperties": {"type": "string"}},
                "note": {"type": ["string", "null"]},
            },
            "required": list(values),
        }
    )
    provider, send = _endpoint(
        adapter,
        [
            _reply(adapter, [("s", "tools__search", {"query": "demo"})]),
            _reply(adapter, [("l", "tools__load", {"name": "demo__read"})]),
            _reply(
                adapter,
                [("a", "demo__read", values), ("b", "demo__read", {**values, "note": None})],
            ),
            _reply(adapter),
            _reply(adapter),
        ],
    )
    assert {a.name for a in _ROUTES} == set(registry._PROVIDER_NAMES)
    seen = []

    def gate(active, history):
        specs = [
            WireSpec(
                "tools__search",
                "search",
                {"type": "object", "properties": {"query": {"type": "string"}}},
            ),
            WireSpec(
                "tools__load",
                "load",
                with_plain_param(
                    {
                        "type": "object",
                        "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
                        "required": ["ids"],
                    }
                ),
            ),
        ]
        if ("tools__load", {"ids": ["demo__read"]}) in seen:
            specs.append(WireSpec("demo__read", "read", schema))
        return specs

    async def execute(call):
        seen.append((call.name, call.arguments))
        return ToolResult(call.id, call.name, "result", is_error=call.id == "b")

    turn, history = await run_tool_loop(provider, "", [], gate, execute)
    assert turn.text == "done" and "private" not in repr(history)
    assert seen == [
        ("tools__search", {"query": "demo"}),
        ("tools__load", {"ids": ["demo__read"]}),
        ("demo__read", values),
        ("demo__read", {**values, "note": None}),
    ]
    assert seen[2][1]["flag"] is False and type(seen[2][1]["count"]) is int
    await provider.complete("", history, [])
    first, _, third, last, again = [entry.kwargs for entry in send.await_args_list]
    assert _schemas(first)["tools__load"]["required"] == ["name"]
    assert "demo__read" not in _schemas(first)
    assert _schemas(third)["demo__read"] == schema
    if adapter is GeminiProvider:
        parts = last["contents"][-2]["parts"]
        assert parts[0]["thought_signature"] == b"signed" and parts[-1] == {"text": ""}
        assert [p["function_response"]["id"] for p in last["contents"][-1]["parts"]] == ["a", "b"]
        assert again["contents"][-1]["parts"][0]["thought"] is True
    elif adapter is AnthropicProvider:
        assert [b["type"] for b in last["messages"][-2]["content"]] == [
            "text",
            "thinking",
            "tool_use",
            "tool_use",
        ]
        assert [(b["tool_use_id"], b["is_error"]) for b in last["messages"][-1]["content"]] == [
            ("a", False),
            ("b", True),
        ]
        assert again["messages"][-1]["content"][1]["signature"] == "signed"
    else:
        assert [m["tool_call_id"] for m in last["messages"][-2:]] == ["a", "b"]
        assert json.loads(last["messages"][-1]["content"])["status"] == "error"
        assert json.loads(third["messages"][-2]["tool_calls"][0]["function"]["arguments"]) == {
            "name": "demo__read"
        }
    other, out = _endpoint(adapter, [_reply(adapter)])
    await other.complete("", history, [])
    assert "private" not in str(out.await_args.kwargs)


@pytest.mark.parametrize("adapter", _ROUTES)
async def test_projection_invalid_finish(adapter):
    provider, _ = _endpoint(adapter, [_reply(adapter, [("a", "read", {})], invalid=True)])
    execute = AsyncMock()
    with pytest.raises(ProviderError):
        await run_tool_loop(provider, "", [], [WireSpec("read", "read")], execute)
    execute.assert_not_awaited()


async def test_projection_ambiguous_gemini():
    provider, _ = _endpoint(
        GeminiProvider,
        [_reply(GeminiProvider, [(None, "read", {}), (None, "read", {})]), _reply(GeminiProvider)],
    )
    execute = AsyncMock(return_value=ToolResult("x", "read", "ok"))
    with pytest.raises(ProviderError):
        await run_tool_loop(provider, "", [], [WireSpec("read", "read")], execute)
    execute.assert_not_awaited()


def test_projection_strict_budget():
    from aether.llm.projection import project

    spec = WireSpec(
        "read",
        "read",
        with_plain_param(
            {
                "type": "object",
                "properties": {
                    "x": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}]}
                },
            }
        ),
    )
    single = project([spec], strict_limits={"optional": 2, "unions": 1})
    assert single.strict and single.tools[0].input_schema["additionalProperties"] is False
    assert ("read", "properties", "x", "anyOf", 0, "minimum") in single.local
    for limits in ({"optional": 3, "unions": 2}, {"optional": 4, "unions": 1}):
        pair = project([spec], strict_limits=limits, private_output=spec.input_schema)
        assert not pair.strict and pair.tools == [spec]
    assert not project(
        [WireSpec("map", "", {"type": "object", "additionalProperties": True})],
        strict_limits={"optional": 0, "unions": 0},
    ).strict


async def test_projection_hosted_deepseek_fixture():
    class HostedFixture(OpenAIProvider):
        name = "deepseek-fixture"
        reasoning_field = "reasoning_content"

    replies = [
        _reply(HostedFixture, [("a", "read", {})]),
        _reply(HostedFixture),
        _reply(HostedFixture),
    ]
    for reply in replies:
        reply.choices[0].message.reasoning_content = "private"
    provider, send = _endpoint(HostedFixture, replies)
    _, history = await run_tool_loop(
        provider,
        "",
        [],
        [WireSpec("read", "read")],
        AsyncMock(return_value=ToolResult("a", "read", "ok")),
    )
    await provider.complete("", history, [])
    messages = send.await_args.kwargs["messages"]
    assert [m["reasoning_content"] for m in messages if m["role"] == "assistant"] == [
        "private",
        "private",
    ]
    assert messages[2]["tool_call_id"] == "a" and "private" not in repr(history)
    other, out = _endpoint(NvidiaProvider, [_reply(NvidiaProvider)])
    await other.complete("", history, [])
    assert "private" not in str(out.await_args.kwargs)


@pytest.mark.parametrize("adapter", [OpenAIProvider, AnthropicProvider])
async def test_projection_strict_endpoint_and_model(monkeypatch, adapter):
    provider, send = _endpoint(adapter, [_reply(adapter) for _ in range(4)])
    route = TOOL_ROUTES[provider.name]
    monkeypatch.setitem(
        route.strict_limits, ("https://fixture.invalid", "fixture-v1"), {"optional": 1, "unions": 1}
    )
    required = WireSpec(
        "read",
        "read",
        {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": 0}},
            "required": ["n"],
        },
    )
    optional = WireSpec("other", "other", with_plain_param(required.input_schema))
    await provider.complete("", [], [required])
    await provider.complete("", [], [required, optional])
    provider.model = "other"
    await provider.complete("", [], [required])
    provider.model = "fixture-v1"
    provider.client.base_url = "https://other.invalid"
    await provider.complete("", [], [required])

    def flags(request):
        return [tool.get("function", tool).get("strict", False) for tool in request.kwargs["tools"]]

    assert [flags(r) for r in send.await_args_list] == [
        [True],
        [adapter is AnthropicProvider] * 2,
        [False],
        [False],
    ]


async def test_projection_rejects_lossy_loader():
    provider, send = _endpoint(OpenAIProvider, [])
    spec = WireSpec(
        "tools__load",
        "load",
        {
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": "string"}, "minItems": 2}},
        },
    )
    with pytest.raises(ProviderError):
        await provider.complete("", [], [spec])
    send.assert_not_awaited()


@pytest.mark.parametrize("adapter", _ROUTES)
async def test_projection_uses_existing_gate(adapter):
    from test_agent_loop import LoopKit, _msg
    from test_tool_layer import _add_loader, _add_mail

    provider, send = _endpoint(
        adapter,
        [
            _reply(adapter, [("l", "tools__load", {"name": "mail__read"})]),
            _reply(adapter, [("r", "mail__read", {})]),
            _reply(adapter),
        ],
    )
    kit = LoopKit(provider)
    _add_loader(kit)
    _add_mail(kit)
    kit.loop.submit_message(_msg("read my mail"))
    await kit.loop._tick()
    assert "mail__read" not in _schemas(send.await_args_list[0].kwargs)
    assert "mail__read" in _schemas(send.await_args_list[1].kwargs)
    assert send.await_count == 3
    assert kit.connector.sent == ["done"]
    assert kit.executed == [("mail__read", {})]
    trace = kit.traces.created[-1]["payload"]
    assert "signed" not in repr(trace) and "private" not in repr(trace)


async def test_projection_targeted_variant(monkeypatch):
    route = TOOL_ROUTES["ollama"]
    monkeypatch.setitem(
        route.single_fields,
        ("https://fixture.invalid", "fixture-v1"),
        {"demo__read": ("item", "items")},
    )
    spec = WireSpec(
        "demo__read",
        "read",
        {
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "string"}}},
            "required": ["items"],
        },
    )
    provider, send = _endpoint(
        OllamaProvider,
        [
            _reply(OllamaProvider, [("a", "demo__read", {"item": "東京"})]),
            _reply(OllamaProvider, [("b", "demo__read", {"item": "東京", "items": []})]),
        ],
    )
    turn = await provider.complete("", [], [spec])
    assert turn.tool_calls[0].arguments == {"items": ["東京"]}
    assert _schemas(send.await_args.kwargs)["demo__read"]["required"] == ["item"]
    conflict = await provider.complete("", [], [spec])
    assert conflict.tool_calls[0].parse_error
    provider.model = "unverified"
    assert provider.projection([spec]).tools == [spec]


async def test_projection_private_replay_stays_on_endpoint():
    reply = _reply(NvidiaProvider, [("a", "demo__read", {})])
    reply.choices[0].message.tool_calls[0].function.arguments = '{"private":'
    reply.choices[0].message.reasoning_content = "unsupported"
    provider, send = _endpoint(
        NvidiaProvider, [reply, _reply(NvidiaProvider), _reply(NvidiaProvider)]
    )
    execute = AsyncMock()
    _, history = await run_tool_loop(provider, "", [], [WireSpec("demo__read", "read")], execute)
    execute.assert_not_awaited()
    assert "private" in str(send.await_args.kwargs) and "unsupported" not in str(
        send.await_args.kwargs
    )
    provider.client.base_url = "https://other.invalid"
    await provider.complete("", history, [])
    assert "private" not in str(send.await_args.kwargs)


@pytest.mark.parametrize("adapter", _ROUTES)
async def test_projection_incomplete_private_output(adapter):
    from aether.agent import triage

    provider, send = _endpoint(
        adapter, [_reply(adapter, [("t", triage.TRIAGE_TOOL, {"decision": "send"})], invalid=True)]
    )
    turn = await provider.complete("", [], [triage.triage_spec()])
    assert set(_schemas(send.await_args.kwargs)) == {triage.TRIAGE_TOOL}
    assert not triage._parse(turn).deliver


@pytest.mark.parametrize(
    "adapter,host,model",
    [
        (AnthropicProvider, "https://api.anthropic.com", LLMConfig().model),
        (OpenAIProvider, "https://api.openai.com/v1/", "gpt-4.1-2025-04-14"),
    ],
)
async def test_documented_strict_routes(adapter, host, model):
    from aether.agent.triage import triage_spec

    provider, send = _endpoint(adapter, [_reply(adapter) for _ in range(4)])
    provider.client.base_url = host
    provider.model = model
    spec = WireSpec(
        "read",
        "read",
        {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": 1}},
            "required": ["n"],
        },
    )
    await provider.complete("", [], [spec])
    await provider.complete("", [], [triage_spec()])
    provider.client.base_url = "https://proxy.invalid"
    await provider.complete("", [], [spec])
    provider.client.base_url = host
    provider.model = "unknown"
    await provider.complete("", [], [spec])
    first, private, proxy, unknown = [c.kwargs for c in send.await_args_list]

    def strict(request):
        tool = request["tools"][0]
        return tool.get("function", tool).get("strict", False)

    assert strict(first)
    assert _schemas(first)["read"]["additionalProperties"] is False
    assert strict(private) is (adapter is AnthropicProvider)
    assert not strict(proxy) and not strict(unknown)
    assert _schemas(proxy)["read"] == spec.input_schema
    if adapter is OpenAIProvider:
        assert first["parallel_tool_calls"] is False
        assert "parallel_tool_calls" not in private


def test_claude_strict_request_limits():
    provider, _ = _endpoint(AnthropicProvider, [])
    provider.model = LLMConfig().model
    provider.client.base_url = "https://api.anthropic.com"
    tools = [WireSpec(f"tool_{i}", "read") for i in range(21)]
    assert provider.projection(tools[:-1]).strict
    assert not provider.projection(tools).strict
    for count, kind in [(24, "string"), (16, ["string", "null"])]:
        props = {str(i): {"type": kind} for i in range(count)}
        spec = WireSpec("read", "read", {"type": "object", "properties": props})
        assert provider.projection([spec]).strict
        props["extra"] = {"type": kind}
        assert not provider.projection([spec]).strict


@pytest.mark.parametrize(
    "field",
    [
        {},
        {"type": "array"},
        {"type": "object", "additionalProperties": True},
        {"type": "string", "anyOf": [{"type": "string"}]},
        {"type": "string", "enum": [{}]},
        {"type": "invalid"},
    ],
)
def test_strict_unsupported_schema_preserves_ordinary_input(field):
    from aether.llm.projection import project

    spec = WireSpec("read", "read", {"type": "object", "properties": {"value": field}})
    result = project([spec], strict_limits={"optional": 1, "unions": 1})
    assert not result.strict and result.tools == [spec]


@pytest.mark.parametrize("adapter", [AnthropicProvider, OpenAIProvider])
async def test_strict_rejection_retries_only_schema_errors(adapter):
    class Rejection(Exception):
        status_code = 400
        param = "tools[0].input_schema"
        code = "invalid_function_parameters"

    unrelated = Rejection()
    unrelated.param = "messages"
    unrelated.code = "invalid_request"
    provider, send = _endpoint(adapter, [Rejection(), _reply(adapter), unrelated])
    provider.client.base_url, provider.model = (
        ("https://api.anthropic.com", "claude-opus-5")
        if adapter is AnthropicProvider
        else ("https://api.openai.com/v1/", "gpt-4.1")
    )
    spec = WireSpec(
        "read",
        "read",
        {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": 1}},
            "required": ["n"],
        },
    )
    await provider.complete("", [], [spec])
    first, retry = [c.kwargs for c in send.await_args_list]
    assert _schemas(first)["read"] != spec.input_schema
    assert _schemas(retry)["read"] == spec.input_schema
    assert "strict" not in repr(retry["tools"]) and "parallel_tool_calls" not in retry
    with pytest.raises(ProviderError):
        await provider.complete("", [], [spec])
    assert send.await_count == 3


async def test_claude_strict_core_keeps_open_alert_arguments():
    from test_agent_loop import LoopKit

    from aether.agent.outcomes import outcome_specs
    from aether.agent.tools import register_native_tools

    provider, send = _endpoint(AnthropicProvider, [_reply(AnthropicProvider)])
    provider.client.base_url = "https://api.anthropic.com"
    provider.model = LLMConfig().model
    kit = LoopKit(provider)
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=None,
        capture_box=kit.capture_box,
        alerts=NS(),
    )
    tools = kit.tools.core_specs() + outcome_specs(solicited=True)
    await provider.complete("", [], tools)
    wire = {t["name"]: t for t in send.await_args.kwargs["tools"]}
    assert wire["tools__load"].get("strict") and wire["message__send"].get("strict")
    assert not wire["alerts__create"].get("strict")
    assert wire["alerts__create"]["input_schema"] == next(
        t.input_schema for t in tools if t.name == "alerts__create"
    )


@pytest.mark.parametrize("adapter", [AnthropicProvider, OpenAIProvider])
async def test_strict_sdk_wire_keeps_local_validation(adapter):
    import httpx
    from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
    from openai import AsyncOpenAI

    if adapter is AnthropicProvider and not issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
        import httpx2 as httpx

    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        calls = [("a", "read", {"n": 0})] if len(requests) == 1 else []
        return httpx.Response(
            200, json=_reply(adapter, calls).model_dump(mode="json", exclude_none=True)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        if adapter is AnthropicProvider:
            sdk = AsyncAnthropic(
                api_key="fake", base_url="https://api.anthropic.com", http_client=http
            )
            provider = adapter(sdk, LLMConfig().model)
        else:
            sdk = AsyncOpenAI(
                api_key="fake", base_url="https://api.openai.com/v1", http_client=http
            )
            provider = adapter(sdk, "gpt-4.1")
        execute = AsyncMock()
        tool = WireSpec(
            "read",
            "read",
            {
                "type": "object",
                "properties": {"n": {"type": "integer", "minimum": 1}},
                "required": ["n"],
            },
        )
        await run_tool_loop(provider, "", [], [tool], execute)
        execute.assert_not_awaited()
        assert len(requests) == 2
        declaration = requests[0]["tools"][0]
        assert declaration.get("function", declaration)["strict"] is True
        assert "minimum" not in _schemas(requests[0])["read"]["properties"]["n"]


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-3.1-flash-lite"])
@pytest.mark.parametrize("version", ["v1beta", "v1"])
async def test_gemini_validated_wire(model, version):
    from unittest.mock import patch

    from google import genai

    if version == "v1":
        provider = GeminiProvider.build("fake", model)
        client = provider.client
    else:
        client = genai.Client(
            api_key="fake",
            http_options={
                "base_url": "https://generativelanguage.googleapis.com/",
                "api_version": version,
            },
        )
        provider = GeminiProvider(client, model)
    assert provider.scope[-2] == version
    with patch.object(client._api_client, "async_request", new_callable=AsyncMock) as send:
        send.return_value = NS(
            body=json.dumps(
                {"candidates": [{"content": {"parts": [{"text": "done"}]}, "finishReason": "STOP"}]}
            ),
            headers={},
        )
        turn = await provider.complete("", [Message.user("hi")], [WireSpec("read", "read")])
        assert turn.text == "done"
        body = send.await_args.args[2]
        assert body["tools"]
        if version == "v1beta":
            assert body["toolConfig"]["functionCallingConfig"]["mode"] == "VALIDATED"
        else:
            assert "toolConfig" not in body
        await provider.complete("", [Message.user("hi")], [])
        assert "toolConfig" not in send.await_args.args[2]
        provider.model = "unknown"
        await provider.complete("", [Message.user("hi")], [WireSpec("read", "read")])
        assert "toolConfig" not in send.await_args.args[2]
    await client.aio.aclose()
    client.close()
