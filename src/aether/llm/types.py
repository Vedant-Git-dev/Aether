"""Unified, provider-agnostic message and tool model.

Every adapter converts between this internal shape and its SDK's native
format, so the agent loop, tool namespace, and persistence never see a
provider-specific structure. Only the adapter modules know what Claude,
OpenAI, Gemini, or Ollama actually speak.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from ..tools.result import ToolOutcome

Role = Literal["user", "assistant", "tool"]


@dataclass
class TextBlock:
    text: str


@dataclass
class ImageBlock:
    """A base64-encoded image for vision turns."""

    data_b64: str
    media_type: str  # "image/png" | "image/jpeg" | ...


@dataclass
class VideoBlock:
    """A base64-encoded video for providers that watch video natively.
    Only reaches an adapter whose `supports_video` said yes — the others
    raise rather than silently drop it."""

    data_b64: str
    media_type: str  # "video/mp4" | "video/webm" | ...


@dataclass
class AudioBlock:
    """A base64-encoded audio clip for providers that listen natively.
    Only reaches an adapter whose `supports_audio` said yes."""

    data_b64: str
    media_type: str  # "audio/ogg" | "audio/mpeg" | ...


@dataclass
class ToolCall:
    """A tool invocation proposed by the model."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    # The model's one-sentence account of the call (see PLAIN_PARAM below),
    # lifted out of the arguments by the agent loop before the tool runs.
    # Never part of the wire shape the providers parse into.
    plain: str | None = None
    position: int | None = field(default=None, compare=False)
    original_id: str | None = field(default=None, compare=False)
    parse_error: str | None = None
    intent_key: str = field(default="", compare=False, repr=False)
    effect: bool = field(default=False, compare=False, repr=False)
    _raw_arguments: str | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_wire(cls, call_id: str, name: str, arguments: Any, position: int) -> ToolCall:
        call = cls(call_id, name, position=position, original_id=call_id)
        if isinstance(arguments, dict):
            call.arguments = arguments
        else:
            call.parse_error = "Supply arguments as a JSON object, using {} for no input."
        return call


@dataclass
class ToolResult:
    """The outcome of executing a ToolCall, fed back to the model.

    `name` is carried alongside `tool_call_id` because Anthropic and OpenAI
    pair results by id while Gemini pairs them by function name.
    """

    tool_call_id: str
    name: str
    content: str
    is_error: bool = False
    status: str = "ok"
    outcome: ToolOutcome | None = None
    pending_ref: int | str | None = None
    # Local preflight decision only; never part of the model-visible outcome.
    end_turn: bool = False

    def __post_init__(self) -> None:
        if self.outcome is None:
            if self.is_error and self.status == "ok":
                self.status = "error"
            self.outcome = ToolOutcome(
                self.status, self.content or "No visible results.", pending_ref=self.pending_ref
            )
        self.pending_ref = self.outcome.pending_ref
        self.status = self.outcome.status
        self.is_error = self.outcome.is_error

    @classmethod
    def from_outcome(cls, call_id: str, name: str, outcome: ToolOutcome) -> ToolResult:
        return cls(call_id, name, outcome.message, outcome=outcome)

    def envelope(self) -> dict[str, Any]:
        return self.outcome.envelope(self.tool_call_id)

    def model_content(self) -> str:
        return json.dumps(self.envelope(), ensure_ascii=False, separators=(",", ":"))


Block = TextBlock | ImageBlock | VideoBlock | AudioBlock | ToolCall | ToolResult


@dataclass(repr=False)
class Replay:
    scope: tuple
    payload: Any


def replay(message: Message, scope: tuple | None) -> Any:
    extra = message.provider_extra
    if isinstance(extra, Replay):
        return extra.payload if scope == extra.scope else None
    return extra if scope is None else None


def sdk_fields(block: Any) -> dict:
    if hasattr(block, "model_dump"):
        return block.model_dump(exclude_none=True)
    return {
        k: sdk_fields(v) if hasattr(v, "__dict__") else v
        for k, v in vars(block).items()
        if v is not None
    }


@dataclass
class Message:
    role: Role
    blocks: list[Block] = field(default_factory=list)
    # Provider-internal round-trip payload (e.g. Anthropic thinking blocks
    # that must be replayed verbatim on the next request). Produced by a
    # provider's response parser, consumed only by that same provider's
    # request mapper. Everyone else leaves it alone.
    provider_extra: Any = field(default=None, repr=False)

    @property
    def text(self) -> str:
        """Concatenated text content (tool calls and results excluded)."""
        return "".join(b.text for b in self.blocks if isinstance(b, TextBlock))

    @property
    def tool_calls(self) -> list[ToolCall]:
        return [b for b in self.blocks if isinstance(b, ToolCall)]

    # -- constructors for the common shapes ---------------------------------

    @classmethod
    def user(
        cls,
        text: str,
        images: list[ImageBlock] | None = None,
        videos: list[VideoBlock] | None = None,
        audio: list[AudioBlock] | None = None,
    ) -> Message:
        blocks: list[Block] = [TextBlock(text)]
        if images:
            blocks.extend(images)
        if videos:
            blocks.extend(videos)
        if audio:
            blocks.extend(audio)
        return cls("user", blocks)

    @classmethod
    def assistant(
        cls,
        text: str = "",
        tool_calls: list[ToolCall] | None = None,
        provider_extra: Any = None,
    ) -> Message:
        blocks: list[Block] = []
        if text:
            blocks.append(TextBlock(text))
        if tool_calls:
            blocks.extend(tool_calls)
        return cls("assistant", blocks, provider_extra)

    @classmethod
    def tool_results(cls, results: list[ToolResult]) -> Message:
        return cls("tool", list(results))


@dataclass
class WireSpec:
    """A tool exposed to the model: name, description, JSON Schema."""

    name: str
    description: str
    input_schema: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    # Where the tool came from: "native" or an MCP server name. Informational
    # only — authz classifies on the tool name.
    source: str = "native"


# Every tool's schema carries an optional `_plain`: the model's own
# one-sentence account of the call, for the user's activity log. The agent
# loop strips it before the tool ever runs (AgentLoop._execute) and records
# it on the trace; the panel renders it scrubbed, never trusting it.
PLAIN_PARAM = "_plain"

_PLAIN_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": (
        "One short plain-language sentence for the user's activity log: what "
        "you are doing and why — plain words, people's names where you know "
        "them, never a raw tool name, JSON, secrets, or an argument dump."
    ),
}


def with_plain_param(schema: dict[str, Any]) -> dict[str, Any]:
    """A copy of a tool's input schema with the optional `_plain` property
    added — see PLAIN_PARAM."""
    props = dict(schema.get("properties") or {})
    props[PLAIN_PARAM] = _PLAIN_PROPERTY
    return {**schema, "properties": props}


@dataclass(frozen=True)
class Usage:
    """One completion's token accounting, as the provider reported it.

    `cache_read_tokens` is the part of the input served from a prompt cache
    (Anthropic, OpenAI, Gemini, and Groq report it); `cache_write_tokens` is
    what was written into one (Anthropic only). Ollama and NVIDIA report
    none, so zeros there mean "not reported", not "none used".
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
        }


@dataclass
class Turn:
    """One provider completion: assistant output before tool execution."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = "end_turn"
    provider_extra: Any = field(default=None, repr=False)
    usage: Usage = field(default_factory=Usage)
    confirm_repeat: bool = False
