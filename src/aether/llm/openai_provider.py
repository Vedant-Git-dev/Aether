"""OpenAI adapter — official `openai` SDK (chat completions).

Also the base for the Ollama adapter, which speaks this wire format.
"""

from __future__ import annotations

import json
from contextlib import suppress
from typing import Any

from openai import AsyncOpenAI

from .base import ProviderError
from .projection import ToolAdapter
from .types import (
    AudioBlock,
    ImageBlock,
    Message,
    Replay,
    TextBlock,
    ToolCall,
    ToolResult,
    Turn,
    Usage,
    VideoBlock,
    WireSpec,
    replay,
)


def messages_to_openai(
    system: str, messages: list[Message], *, scope: tuple | None = None
) -> list[dict[str, Any]]:
    """Internal messages -> OpenAI chat-completions bodies (system included)."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for msg in messages:
        if msg.role == "user":
            parts: list[dict[str, Any]] = []
            for b in msg.blocks:
                if isinstance(b, TextBlock) and b.text:
                    parts.append({"type": "text", "text": b.text})
                elif isinstance(b, ImageBlock):
                    parts.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{b.media_type};base64,{b.data_b64}"},
                        }
                    )
                elif isinstance(b, (VideoBlock, AudioBlock)):
                    # this wire carries text and images only — reaching here
                    # means a role was admitted that shouldn't have been
                    raise ProviderError(
                        f"{type(b).__name__} cannot travel on the openai wire — "
                        "user media is never silently dropped"
                    )
            if parts:
                # Plain text-only messages keep the simple string form —
                # some OpenAI-compatible backends only accept that shape.
                if len(parts) == 1 and parts[0].get("type") == "text":
                    out.append({"role": "user", "content": parts[0]["text"]})
                else:
                    out.append({"role": "user", "content": parts})
        elif msg.role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": msg.text or None}
            extra = replay(msg, scope)
            if isinstance(extra, dict) and scope:
                entry.update(extra)
            if msg.tool_calls and "tool_calls" not in entry:
                entry["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": tc._raw_arguments
                            if scope is None and tc._raw_arguments is not None
                            else json.dumps(tc.arguments),
                        },
                    }
                    for tc in msg.tool_calls
                ]
            out.append(entry)
        elif msg.role == "tool":
            for b in msg.blocks:
                if isinstance(b, ToolResult):
                    out.append(
                        {
                            "role": "tool",
                            "tool_call_id": b.tool_call_id,
                            "content": b.model_content(),
                        }
                    )
    return out


def tools_to_openai(tools: list[WireSpec]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.input_schema,
            },
        }
        for t in tools
    ]


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate argument key")
    return obj


def _invalid_constant(value: str) -> None:
    raise ValueError("Invalid JSON constant")


def turn_from_openai(
    response: Any, *, scope: tuple | None = None, reasoning_field: str | None = None
) -> Turn:
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise ProviderError("openai: response contained no choices")
    choice = choices[0]
    message = choice.message
    calls: list[ToolCall] = []
    extra = {}
    raw_calls = []
    reasoning = getattr(message, reasoning_field, None) if reasoning_field else None
    if isinstance(reasoning, str):
        extra[reasoning_field] = reasoning
    for position, tc in enumerate(getattr(message, "tool_calls", None) or []):
        function = getattr(tc, "function", None)
        raw = getattr(function, "arguments", None)
        parsed = None
        if isinstance(raw, str):
            with suppress(ValueError, RecursionError):
                parsed = json.loads(
                    raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
                )
        call = ToolCall.from_wire(
            getattr(tc, "id", None), getattr(function, "name", None), parsed, position
        )
        if scope:
            raw_calls.append(
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": raw if isinstance(raw, str) else "",
                    },
                }
            )
        elif call.parse_error:
            call._raw_arguments = raw if isinstance(raw, str) else ""
        calls.append(call)
    if raw_calls:
        extra["tool_calls"] = raw_calls
    finish = getattr(choice, "finish_reason", None)
    reason = "error"
    if finish == "length":
        reason = "max_output_tokens"
    elif finish == "tool_calls":
        reason = "tool_use"
    elif finish == "stop" and not calls:
        reason = "end_turn"
    return Turn(
        text=getattr(message, "content", None) or "",
        tool_calls=calls,
        stop_reason=reason,
        provider_extra=Replay(scope, extra) if scope and extra else None,
        usage=_usage_from_openai(getattr(response, "usage", None)),
    )


def _usage_from_openai(usage: Any) -> Usage:
    """The OpenAI-compatible usage shape, tolerated as an object or a dict.

    Groq, Ollama and NVIDIA all speak this shape; only some report cached
    tokens. A missing or malformed number reads as zero, never a crash.
    """
    if usage is None:
        return Usage()
    cached = _number(usage, "prompt_tokens_details", "cached_tokens")
    return Usage(
        input_tokens=_number(usage, "prompt_tokens"),
        output_tokens=_number(usage, "completion_tokens"),
        cache_read_tokens=cached,
    )


def _number(usage: Any, name: str, nested: str | None = None) -> int:
    value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    if nested is not None:
        value = value.get(nested) if isinstance(value, dict) else getattr(value, nested, None)
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


class OpenAIProvider(ToolAdapter):
    name = "openai"
    reasoning_field: str | None = None
    supports_tools = True

    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        max_tokens: int = 16000,
        supports_vision: bool = True,
        # Current OpenAI models take max_completion_tokens; Ollama's
        # compatible endpoint expects the older max_tokens spelling. None
        # sends no token cap at all — the provider's own ceiling applies
        # (the Groq adapter's choice, see groq_provider).
        max_tokens_param: str | None = "max_completion_tokens",
    ) -> None:
        self.client = client
        self._replay_id = object()
        self.model = model
        self.max_tokens = max_tokens
        self.supports_vision = supports_vision
        self.max_tokens_param = max_tokens_param

    @classmethod
    def build(cls, api_key: str, model: str, max_tokens: int = 16000) -> OpenAIProvider:
        if not api_key:
            raise ProviderError(
                "llm.provider is openai but OPENAI_API_KEY is not set — "
                "add it to .env, or point llm.provider at a different provider in config.yaml"
            )
        return cls(AsyncOpenAI(api_key=api_key), model, max_tokens)

    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[WireSpec],
    ) -> Turn:
        scope = self.scope
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages_to_openai(system, messages, scope=scope),
        }
        if self.max_tokens_param:
            kwargs[self.max_tokens_param] = self.max_tokens
        projection, response = await self.request(
            self.client.chat.completions.create, kwargs, tools, tools_to_openai
        )
        return projection.decode(
            turn_from_openai(response, scope=scope, reasoning_field=self.reasoning_field)
        )
