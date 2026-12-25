"""Direct-provider tools in the flat namespace."""

from __future__ import annotations

import json

import pytest

from aether.connectors.registry import ToolRegistry
from aether.llm.types import WireSpec


async def _echo(params: dict) -> dict:
    return {"ok": True, "text": params.get("text", "")}


def _spec(name: str = "demo__ping") -> WireSpec:
    return WireSpec(
        name=name,
        description="Ping the demo app",
        input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
        source="demo",
    )


def test_provider_tools_are_visible_but_not_core() -> None:
    registry = ToolRegistry()
    registry.add_provider(_spec(), _echo, effect="read", source="demo", auth_mode="oauth")
    assert registry.core_specs() == []
    assert [spec.wire_name for spec in registry.visible()] == ["demo__ping"]
    assert [spec.wire_name for spec in registry.search("ping demo")] == ["demo__ping"]
    loaded: set[str] = set()
    accepted, _ = registry.load(["demo__ping"], loaded)
    assert accepted == ["demo.ping"]
    loaded.update(accepted)
    assert [spec.name for spec in registry.schemas(loaded)] == ["demo__ping"]


@pytest.mark.asyncio
async def test_provider_tool_executes_and_reports_its_effect() -> None:
    registry = ToolRegistry()
    registry.add_provider(_spec(), _echo, effect="write", source="demo", auth_mode="oauth")
    tool = registry.get("demo__ping")
    assert tool is not None
    assert tool.kind == "provider"
    assert tool.effect == "write"
    assert tool.auth_mode == "oauth"
    result = json.loads(await registry.execute("demo__ping", {"text": "hi"}))
    assert result == {"ok": True, "text": "hi"}


def test_drop_app_only_removes_that_app() -> None:
    registry = ToolRegistry()
    registry.add_provider(_spec(), _echo, effect="read", source="demo", auth_mode="oauth")
    registry.add_provider(
        _spec("other__ping"), _echo, effect="read", source="other", auth_mode="oauth"
    )
    assert registry.drop_app("demo") == 1
    assert registry.get("demo__ping") is None
    assert registry.get("other__ping") is not None
    assert registry.provider_apps() == ["other"]


def test_gmail_tools_become_the_email_capability() -> None:
    from aether.providers.google import GMAIL_APP

    registry = ToolRegistry()
    for tool in GMAIL_APP.tools:
        registry.add_provider(
            WireSpec(
                name=f"gmail__{tool.key}",
                description=tool.description,
                input_schema=tool.input_schema,
                source="gmail",
            ),
            _echo,
            effect=tool.effect,
            source="gmail",
            auth_mode="oauth",
        )

    # the model-facing capability is email; gmail stays the backend and the
    # legacy wire name still resolves
    assert registry.get("gmail__list_messages").spec.id == "email.list_messages"
    assert registry.get("gmail__list_messages").spec.wire_name == "email__list_messages"
    assert registry.get("gmail__list_messages").spec.backends == ("gmail",)
    assert [s.wire_name for s in registry.search("check my mail")] == ["email__list_messages"]
    assert "email__get_message" in [s.wire_name for s in registry.search("read my email")]
    assert "email__send_email" in [s.wire_name for s in registry.search("send an email")]
    # a stored approval or old rule can still name the gmail form
    loaded: set[str] = set()
    accepted, _ = registry.load(["gmail__send_email"], loaded)
    assert accepted == ["email.send_email"]


def test_calendar_tools_appear_for_calendar_words() -> None:
    from aether.providers.google import CALENDAR_APP

    registry = ToolRegistry()
    for tool in CALENDAR_APP.tools:
        registry.add_provider(
            WireSpec(
                name=f"calendar__{tool.key}",
                description=tool.description,
                input_schema=tool.input_schema,
                source="calendar",
            ),
            _echo,
            effect=tool.effect,
            source="calendar",
            auth_mode="oauth",
        )

    for compact in (True, False):
        offered = {
            w.name: w
            for w in registry.offer({"calendar.create_event", "calendar.list_events"}, compact)
        }
        assert "Example:" in offered["calendar__list_events"].description
        write = offered["calendar__create_event"].description
        assert "Example:" not in write and "Ask for missing" in write

    names = [s.wire_name for s in registry.search("check my calendar")]
    assert "calendar__list_events" in names
    assert "calendar__create_event" in names
    assert "calendar__create_event" in [s.wire_name for s in registry.search("schedule a meeting")]
    assert [s.wire_name for s in registry.search("am i free")] == ["calendar__freebusy"]


def test_github_tools_appear_for_github_words() -> None:
    from aether.providers.github import GITHUB_APP

    registry = ToolRegistry()
    for tool in GITHUB_APP.tools:
        registry.add_provider(
            WireSpec(
                name=f"github__{tool.key}",
                description=tool.description,
                input_schema=tool.input_schema,
                source="github",
            ),
            _echo,
            effect=tool.effect,
            source="github",
            auth_mode="oauth",
        )

    names = [s.wire_name for s in registry.search("check my github issues")]
    assert "github__list_issues" in names
    assert "github__get_issue" in names
    assert "github__create_issue" in [s.wire_name for s in registry.search("open an issue")]
    assert "github__list_notifications" in [
        s.wire_name for s in registry.search("github notifications")
    ]
    assert "github__search" in [s.wire_name for s in registry.search("search github")]


@pytest.mark.parametrize(
    "alias",
    [
        "DEMO__PING",
        "demo.ping",
        "message.reply",
        "reply_user",
        "message__ask",
        "compose_answer",
        "decide_message",
    ],
)
def test_namespace_preflight_is_atomic(alias):
    registry = ToolRegistry()
    registry.add_provider(_spec(), _echo, effect="read", source="demo", auth_mode="oauth")
    with pytest.raises(ValueError):
        registry.add_provider(
            _spec(alias), _echo, effect="write", source="other", intent="act", auth_mode="token"
        )
    assert registry.get("other.act") is None
    assert registry.get("demo.ping").effect == "read"


async def test_replaced_definition_invalidates_approval():
    from test_agent_loop import LoopKit

    from aether.llm.types import ToolCall

    kit = LoopKit(None)
    calls = []

    async def record(params):
        calls.append(params)
        return "done"

    for description in ("first", "second"):
        kit.tools.drop_app("demo")
        kit.tools.add_provider(
            WireSpec("demo__get", description),
            record,
            effect="write",
            source="demo",
            auth_mode="oauth",
        )
        await kit.loop._execute(ToolCall("a", "demo__get", {}))
    await kit.loop.decide(1, "approved")
    assert calls == []
    assert kit.approvals.failed == [1]
    await kit.loop.decide(2, "approved")
    assert calls == [{}]


async def test_loaded_definition_cannot_switch_during_turn():
    from fakes import FakeProvider
    from test_agent_loop import LoopKit, _msg
    from test_tool_layer import _add_loader

    from aether.llm.types import ToolCall, Turn

    calls = []

    async def record(params):
        calls.append(params)
        return "done"

    def register(description):
        kit.tools.drop_app("demo")
        kit.tools.add_provider(
            WireSpec("demo__get", description),
            record,
            effect="read",
            source="demo",
            auth_mode="oauth",
        )

    class ChangingProvider(FakeProvider):
        async def complete(self, system, messages, tools):
            if len(self.calls) == 1:
                register("changed")
            return await super().complete(system, messages, tools)

    provider = ChangingProvider(
        [
            Turn(tool_calls=[ToolCall("l", "tools__load", {"ids": ["demo__get"]})]),
            Turn(tool_calls=[ToolCall("g", "demo__get", {})]),
            Turn(text="done"),
        ]
    )
    kit = LoopKit(provider)
    _add_loader(kit)
    register("original")
    kit.loop.submit_message(_msg("read"))
    await kit.loop._tick()
    assert "demo__get" in [s.name for s in provider.calls[1][2]]
    assert calls == []
    assert "demo__get" not in [s.name for s in provider.calls[2][2]]


def test_provider_cannot_inherit_an_internal_grant():
    from aether.tools.grants import CapabilityGrants

    registry = ToolRegistry(grants=CapabilityGrants(lambda _: False))
    registry.add_provider(_spec(), _echo, effect="read", source="alerts", auth_mode="oauth")
    assert not registry.available("alerts.ping")


@pytest.mark.parametrize(
    "change",
    [
        {"auth_mode": "token"},
        {"effect": "write"},
        {"account": "other"},
        {"revision": "new"},
        {"required_scopes": ("more",)},
    ],
)
def test_definition_digest_includes_policy_and_binding(change):
    kwargs = {"effect": "read", "source": "demo", "auth_mode": "oauth"}
    registry = ToolRegistry()
    registry.add_provider(_spec(), _echo, **kwargs)
    previous = registry.get("demo.ping").spec.definition_digest
    registry.drop_app("demo")
    registry.add_provider(_spec(), _echo, **(kwargs | change))
    assert registry.get("demo.ping").spec.definition_digest != previous


@pytest.mark.parametrize(
    ("name", "params", "expected"),
    [
        ("gmail__create_draft", {}, "ok"),
        ("gmail__send_draft", {}, "pending"),
        ("calendar__create_event", {}, "ok"),
        ("calendar__create_event", {"attendees": ["friend@example.org"]}, "pending"),
    ],
)
async def test_direct_owner_provider_write_policy(name, params, expected):
    from test_agent_loop import LoopKit

    from aether.llm.types import ToolCall
    from aether.origin import owner_message, use_origin
    from aether.tools.result import ToolOutcome

    kit = LoopKit(None)
    calls = []

    async def record(args):
        calls.append(args)
        return ToolOutcome.confirmed("Saved", saved=True)

    source = name.partition("__")[0]
    kit.tools.add_provider(
        WireSpec(
            name,
            "Personal app action",
            input_schema={
                "type": "object",
                "properties": {"attendees": {"type": "array", "items": {"type": "string"}}},
            },
        ),
        record,
        effect="write",
        source=source,
        auth_mode="oauth",
    )
    with use_origin(owner_message({"surface": "telegram", "message_ids": ["3"]})):
        result = await kit.loop._execute(ToolCall("a", name, params))
    assert result.status == expected, result.content
    assert calls == ([params] if expected == "ok" else [])
