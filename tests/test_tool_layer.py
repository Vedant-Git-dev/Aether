"""The tool layer end to end: the prompt index, on-demand schemas, the
executor's re-check, and the policy's view of the new names."""

from __future__ import annotations

import pytest
from fakes import FakeProvider
from test_agent_loop import LoopKit, _msg
from test_native_tools import FakeWebTools

from aether.agent.tools import register_native_tools
from aether.authz.policy import Decision, Policy
from aether.config import AuthzRule, ToolsConfig
from aether.connectors.registry import LoadRefusal, ToolRegistry
from aether.llm.types import ToolCall, Turn, Usage, WireSpec
from aether.tools.grants import BackendHealth, CapabilityGrants
from aether.tools.model import ToolSpec


def _add_loader(kit: LoopKit) -> None:
    async def handler(params: dict) -> str:
        return "handled by the turn's loader"

    kit.tools.add_native(
        ToolSpec(
            id="tools.load",
            raw_schema={
                "type": "object",
                "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
                "required": ["ids"],
            },
            capability="tools",
            intent="load",
            summary="Load the full schemas for tool names.",
            description="Load the full schemas for tool names.",
            core=True,
        ),
        handler,
    )


def _add_mail(kit: LoopKit) -> None:
    async def handler(params: dict) -> str:
        kit.executed.append(("mail__read", dict(params)))
        return "2 unread: alice, bob"

    kit.tools.add_native(
        ToolSpec(
            id="mail.read",
            capability="mail",
            intent="read",
            summary="Read the mail.",
            description="Read the mail.",
            backends=("mail",),
        ),
        handler,
    )


async def test_a_deferred_tool_is_named_but_not_offered_until_loaded() -> None:
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall(
                        id="l1",
                        name="tools__load",
                        arguments={"ids": ["mail__read"]},
                    )
                ]
            ),
            Turn(tool_calls=[ToolCall(id="r1", name="mail__read", arguments={})]),
            Turn(text="done"),
        ]
    )
    kit = LoopKit(provider)
    _add_loader(kit)
    _add_mail(kit)

    kit.loop.submit_message(_msg("read my mail"))
    await kit.loop._tick()

    first = {tool.name for tool in provider.calls[0][2]}
    assert "message__send" in first  # a terminal outcome is always ready
    assert "tools__load" in first
    assert "mail__read" not in first  # named in the index, not schematized
    assert "mail__read" in provider.calls[0][0]
    assert "not loaded yet" in provider.calls[0][0]
    # the load lands before the next completion, and the call runs
    assert "mail__read" in {tool.name for tool in provider.calls[1][2]}
    assert kit.executed == [("mail__read", {})]

    calls = kit.traces.created[-1]["payload"]["calls"]
    loader = next(call for call in calls if call["name"] == "tools__load")
    assert loader["decision"] == "allow"
    assert "mail__read" in loader["result"]


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("web__fetch", {"url": "https://example.com/README.md"}),
        ("web__search", {"query": "setup commands"}),
    ],
)
async def test_repeated_web_read_reuses_result_and_allows_answer(name, params) -> None:
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": [name]})]),
            Turn(
                tool_calls=[ToolCall("first", name, {**params, "_plain": "Read the setup guide"})]
            ),
            Turn(tool_calls=[ToolCall("again", name, params)]),
            Turn(text="Run npm install."),
        ]
    )
    kit = LoopKit(provider)
    web = FakeWebTools(fetch_reply="npm install", search_reply="npm install")
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=None,
        capture_box=kit.capture_box,
        web=web,
    )
    kit.loop.submit_message(_msg("tell setup commands"))
    await kit.loop._tick()

    assert kit.connector.sent == ["Run npm install."]
    assert len(web.calls) == 1
    _, history, tools = provider.calls[-1]
    assert history[-2].blocks[0].content == "npm install"
    assert not tools and "No tool calls" in history[-1].text


async def test_a_deferred_tool_called_without_loading_is_refused_not_run() -> None:
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall(id="r1", name="mail__read", arguments={})]),
            Turn(text="done"),
        ]
    )
    kit = LoopKit(provider)
    _add_loader(kit)
    _add_mail(kit)

    kit.loop.submit_message(_msg("read my mail"))
    await kit.loop._tick()

    assert kit.executed == []
    calls = kit.traces.created[-1]["payload"]["calls"]
    refused = next(call for call in calls if call["name"] == "mail__read")
    assert refused["is_error"] is True
    assert "isn't loaded this turn" in refused["result"]
    assert refused["error"]["next"] == "load"
    assert "tools__load" in refused["result"]


async def test_the_executor_refuses_an_unhealthy_backend_even_when_the_tool_is_loaded() -> None:
    kit = LoopKit(None)
    _add_mail(kit)
    kit.tools.health = BackendHealth(lambda backend: backend != "mail")

    result = await kit.loop._execute(
        ToolCall(id="r1", name="mail__read", arguments={}), origin=None
    )

    assert result.is_error is True
    assert "that action isn't available right now" in result.content
    assert kit.executed == []


async def test_the_new_message_names_are_accepted_as_terminal_outcomes() -> None:
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall(
                        id="r1",
                        name="message__reply",
                        arguments={"reply": "Here is the answer."},
                    )
                ]
            )
        ]
    )
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("first question"))
    await kit.loop._tick()

    assert kit.connector.sent == ["Here is the answer."]
    assert "terminal_miss" not in kit.traces.created[-1]["payload"]


async def test_a_solicited_turn_without_a_terminal_outcome_records_the_miss() -> None:
    provider = FakeProvider([Turn(text="Here is the answer.")])
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("first question"))
    await kit.loop._tick()

    assert kit.connector.sent == ["Here is the answer."]
    assert kit.traces.created[-1]["payload"]["terminal_miss"] is True


def test_a_user_rule_still_matches_the_old_name_of_a_renamed_tool() -> None:
    policy = Policy([AuthzRule(tool_pattern="gmail__send_email", decision="allow", note="my rule")])
    ruling = policy.classify(
        "email__send_email",
        effect="write",
        aliases=("gmail__send_email",),
    )
    assert ruling.decision is Decision.ALLOW
    assert ruling.matched_rule == "user:gmail__send_email"


def test_the_policy_sees_new_internal_names_as_internal() -> None:
    policy = Policy([])
    assert policy.classify("alerts__delete", internal=True).decision is Decision.ALLOW
    assert policy.classify("alerts__delete", internal=True).matched_rule == "builtin:internal"
    assert (
        policy.classify("alerts__create", {"scope": "mail"}, internal=True).matched_rule
        == "builtin:internal"
    )
    # the same name without the registry's word is just a risky verb — an
    # MCP server called alerts must never inherit Aether's own trust
    assert policy.classify("alerts__delete", internal=False).decision is (Decision.REQUIRE_APPROVAL)


def test_an_alert_offer_parks_for_the_user() -> None:
    policy = Policy([])

    offered = policy.classify("alerts__offer", {"scope": "mail"}, internal=True)
    direct = policy.classify(
        "alerts__create", {"title": "landlord", "scope": "mail"}, internal=True
    )

    # an offer is always a card: no path arms a spotted alert silently
    assert offered.decision is Decision.REQUIRE_APPROVAL
    assert offered.matched_rule == "builtin:alert-offer"
    # a direct create does not park here — the tool layer reads the turn's
    # provenance, so content that was read can never arm one
    assert direct.decision is Decision.ALLOW


def test_an_alert_tool_is_registered_as_internal() -> None:
    registry = ToolRegistry()

    async def handler(params: dict) -> str:
        return "ok"

    registry.add_native(
        ToolSpec(
            id="alerts.create",
            capability="alerts",
            intent="create",
            summary="Set an alert.",
            description="Set an alert.",
            risk="write",
            raw_schema={"type": "object", "properties": {}},
            aliases=("alerts__create",),
        ),
        handler,
    )

    assert registry.is_internal("alerts__create") is True
    assert registry.is_internal("alerts__delete") is False  # not on this spec


def _mailbox(kit: LoopKit) -> None:
    async def read(params: dict) -> str:
        return "ok"

    for action in ("list", "read", "search"):
        kit.tools.add_provider(
            WireSpec(f"gmail__{action}", f"{action} mail"),
            read,
            source="gmail",
            effect="read",
            auth_mode="oauth",
        )


async def test_configured_loader_and_index_agree():
    for limit in (1, 2):
        ids = ["email__list", "gmail__list", "email__read", "email__search", "bogus__read"]
        load = ToolCall(id="l", name="tools__load", arguments={"ids": ids})
        provider = FakeProvider([Turn(tool_calls=[load]), Turn(text="done")])
        kit = LoopKit(provider)
        kit.tools.max_loaded = ToolsConfig(max_loaded=limit).max_loaded
        register_native_tools(
            registry=kit.tools,
            events=kit.events,
            entities=None,
            approvals=kit.approvals,
            scheduler=kit.scheduler,
            surfaces=None,
            capture_box=kit.capture_box,
        )
        _mailbox(kit)
        kit.loop.submit_message(_msg("check mail"))
        await kit.loop._tick()
        system, _, specs = provider.calls[0]
        assert "Apps connected right now: email." in system
        assert f"at most {limit} " in system and "at most eight" not in system
        assert f"At most {limit} " in next(s.description for s in specs if s.name == "tools__load")
        assert [s.name for s in provider.calls[1][2] if s.name.startswith("email__")] == [
            "email__list",
            "email__read",
        ][:limit]
        result = kit.traces.created[-1]["payload"]["calls"][0]["result"]
        assert "Already loaded: email__list" in result
        assert "limit reached" in result and "Remaining: 0" in result
        assert "bogus" not in result


def test_loader_hides_unavailable_servers_and_counts_only_new_names():
    from types import SimpleNamespace

    kit = LoopKit(None)
    _mailbox(kit)
    _add_loader(kit)
    kit.tools.attach_mcp(
        SimpleNamespace(
            tool_specs=lambda: [
                WireSpec(f"{app}__read", "read") for app in ("offline", "private", "online")
            ]
        )
    )
    kit.tools.sync_mcp_tools()
    kit.tools.health = BackendHealth(lambda app: app != "offline")
    kit.tools.grants = CapabilityGrants(lambda app: app != "private")
    assert kit.loop._connected_apps() == "email, online"
    generic = kit.loop._plain_unavailable("unknown__read")
    for app in ("offline", "private", "gmail"):
        assert kit.loop._plain_unavailable(f"{app}__missing") == generic
    assert "email" in kit.loop._plain_unavailable("email__missing")
    kit.tools.max_loaded = 2
    hidden = ["offline__read", "private__read", "unknown__read"]
    batch = kit.tools.load_result([*hidden, "tools__load", "gmail__read", "email__read"], set())
    assert batch.accepted == ["email.read"]
    assert batch.present == ["tools.load", "email.read"]
    assert (
        batch.refused == [LoadRefusal(name, "unavailable") for name in hidden]
        and batch.remaining == 1
    )
    for name in hidden:
        assert name not in kit.loop._tool_index([])
        assert kit.tools.load([name], set())[1] == kit.tools.load(["missing"], set())[1]
    batch = kit.tools.load_result(["email__read", "email__list", "email__search"], {"email.read"})
    assert batch.accepted == ["email.list"] and batch.present == ["email.read"]
    assert batch.refused == [LoadRefusal("email.search", "limit")] and batch.remaining == 0


async def test_load_and_input_errors_offer_repairs_without_reloading():
    from aether.agent.traces import panel_payload

    name = "email__list_messages"
    proposals = [
        ("tools__load", {"query": "find email"}),
        ("tools__load", {"ids": ["unknown__action"]}),
        ("tools__load", {"ids": [name]}),
        (name, {}),
        (name, {"private_extra": "secret"}),
        (name, {"query": 42}),
        (name, {"query": "lunch"}),
    ]
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall(str(i), action, params)])
            for i, (action, params) in enumerate(proposals)
        ]
        + [Turn(text="Done")]
    )
    kit = LoopKit(provider)
    _add_loader(kit)

    async def handler(args):
        kit.executed.append((name, args))
        return "Done"

    kit.tools.add_provider(
        WireSpec(
            name,
            "Find messages",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        ),
        handler,
        effect="read",
        source="email",
        auth_mode="oauth",
    )
    kit.loop.submit_message(_msg("Find lunch emails"))
    await kit.loop._tick()
    payload = kit.traces.created[-1]["payload"]
    calls = payload["calls"]
    assert [c["error"]["next"] for c in calls if c.get("error")] == [
        "correct",
        "search",
        "correct",
        "correct",
        "correct",
    ]
    assert [c["error"]["code"] for c in calls[3:6]] == ["missing", "unexpected", "type"]
    assert kit.executed == [(name, {"query": "lunch"})]
    view = panel_payload(payload, "en")["calls"]
    assert "exact action name" in view[0]["result"]
    assert "not available" in view[1]["result"]
    assert "search terms" in view[3]["result"]
    assert "does not accept" in view[4]["result"]
    assert "private_extra" not in view[4]["result"]


@pytest.mark.parametrize("repeat", [True, False])
async def test_wrap_up_never_runs_an_unoffered_call_or_delivers_its_text(repeat):
    from aether.agent.tools import EMPTY_REPLY
    from aether.config import AppConfig

    def proposal(i):
        return Turn(text="unsafe draft", tool_calls=[ToolCall(str(i), "mail__read", {})])

    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["mail__read"]})]),
            proposal(1),
            proposal(2),
            proposal(3) if repeat else Turn(text="Finished"),
        ]
    )
    for turn in provider.turns:
        turn.usage = Usage(input_tokens=10)
    config = AppConfig()
    config.agent.max_tool_iterations = 2
    kit = LoopKit(provider, config=config)
    _add_loader(kit)
    _add_mail(kit)
    kit.loop.submit_message(_msg("Read my mail"))
    await kit.loop._tick()
    assert kit.executed == [("mail__read", {})]
    assert len(provider.calls) == 4
    for system, _, tools in provider.calls[-2:]:
        assert not tools and "Tool use has ended" in system
    assert all(c.id != "2" for m in provider.calls[-1][1] for c in m.tool_calls)
    assert kit.connector.sent == [EMPTY_REPLY if repeat else "Finished"]
    assert kit.traces.created[-1]["payload"]["usage"]["input_tokens"] == 40
