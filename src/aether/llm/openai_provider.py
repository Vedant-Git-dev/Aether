"""OpenAI adapter — official `openai` SDK (chat completions).

Also the base for the Ollama adapter, which speaks this wire format.
"""

from __future__ import annotations

import json
import re
from typing import Any

from openai import AsyncOpenAI

from ..vault.egress import require_model_access
from .base import ProviderError
from .types import (
    AudioBlock,
    ImageBlock,
    Message,
    TextBlock,
    ToolCall,
    ToolResult,
    Turn,
    Usage,
    VideoBlock,
    WireSpec,
)


def messages_to_openai(system: str, messages: list[Message]) -> list[dict[str, Any]]:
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
            if isinstance(msg.provider_extra, dict):
                for key in ("reasoning", "reasoning_content"):
                    if key in msg.provider_extra:
                        entry[key] = msg.provider_extra[key]
            if msg.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments),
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
                            "content": b.content,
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


def turn_from_openai(response: Any, *, provider: str = "openai") -> Turn:
    """SDK response -> internal Turn. Tolerates malformed tool arguments:
    a model that emits invalid JSON still yields a call with empty args for
    the tool layer to report as an error."""
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise ProviderError("openai: response contained no choices")
    choice = choices[0]
    message = choice.message
    calls: list[ToolCall] = []
    for tc in getattr(message, "tool_calls", None) or []:
        calls.append(ToolCall(tc.id, tc.function.name, _arguments(tc.function.arguments)))
    finish = getattr(choice, "finish_reason", None)
    reason = {"tool_calls": "tool_use", "length": "max_output_tokens"}.get(finish, "end_turn")
    text = getattr(message, "content", None) or ""
    thinking = ""
    extra = None
    if provider in {"groq", "ollama", "nvidia"}:
        field = "reasoning_content" if provider == "nvidia" else "reasoning"
        value = getattr(message, field, None)
        if isinstance(value, str) and value:
            thinking = value
            if provider in {"nvidia", "ollama"}:
                extra = {field: value}
        if provider == "groq" and (match := re.match(r"\s*<think>(.*?)</think>", text, re.S)):
            thinking = thinking or match[1].strip()
            text = text[match.end() :].lstrip()
    return Turn(
        text=text,
        tool_calls=calls,
        stop_reason=reason,
        provider_extra=extra,
        thinking=thinking,
        usage=_usage_from_openai(getattr(response, "usage", None)),
    )


def _arguments(value: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _responses_input(messages: list[Message]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "assistant" and isinstance(message.provider_extra, list):
            items.extend(message.provider_extra)
            continue
        for item in messages_to_openai("", [message])[1:]:
            role, content = item["role"], item["content"]
            if role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": item["tool_call_id"],
                        "output": content,
                    }
                )
                continue
            if isinstance(content, list):
                content = [
                    {"type": "input_text", "text": part["text"]}
                    if part["type"] == "text"
                    else {
                        "type": "input_image",
                        "image_url": part["image_url"]["url"],
                        "detail": "auto",
                    }
                    for part in content
                ]
            if content:
                items.append({"role": role, "content": content})
            for call in item.get("tool_calls", ()):
                items.append({"type": "function_call", "call_id": call["id"], **call["function"]})
    return items


def turn_from_responses(response: Any) -> Turn:
    calls = []
    summaries = []
    replay = []
    for item in response.output:
        if item.type == "function_call":
            calls.append(ToolCall(item.call_id, item.name, _arguments(item.arguments)))
        elif item.type == "reasoning":
            summaries.extend(part.text for part in item.summary if part.type == "summary_text")
        if item.type in {"function_call", "reasoning", "message"}:
            replay.append(item.model_dump(exclude_none=True))
    usage = response.usage
    return Turn(
        text=response.output_text,
        tool_calls=calls,
        stop_reason="tool_use" if calls else "end_turn",
        provider_extra=replay or None,
        usage=Usage(
            input_tokens=_number(usage, "input_tokens"),
            output_tokens=_number(usage, "output_tokens"),
            cache_read_tokens=_number(usage, "input_tokens_details", "cached_tokens"),
        ),
        thinking="\n\n".join(summaries),
        thinking_is_summary=True,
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


class OpenAIProvider:
    name = "openai"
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
        require_model_access(self, tools)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages_to_openai(system, messages),
        }
        if self.max_tokens_param:
            kwargs[self.max_tokens_param] = self.max_tokens
        if tools:
            kwargs["tools"] = tools_to_openai(tools)
        try:
            if (
                self.name == "openai"
                and self.model.startswith(("gpt-5", "o3", "o4-mini"))
                and "-chat" not in self.model
            ):
                response = await self.client.responses.create(
                    model=self.model,
                    instructions=system,
                    input=_responses_input(messages),
                    tools=[
                        {"type": "function", **tool["function"], "strict": False}
                        for tool in tools_to_openai(tools)
                    ],
                    max_output_tokens=self.max_tokens,
                    reasoning={"summary": "auto"},
                    include=["reasoning.encrypted_content"],
                    store=False,
                )
                return turn_from_responses(response)
            if self.name == "groq" and self.model.startswith(("qwen/qwen3", "deepseek-r1")):
                kwargs["extra_body"] = {"reasoning_format": "parsed"}
            response = await self.client.chat.completions.create(**kwargs)
        except Exception as exc:
            raise ProviderError(f"{self.name} call failed: {exc}") from exc
        return turn_from_openai(response, provider=self.name)
