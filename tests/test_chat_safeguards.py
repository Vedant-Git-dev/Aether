"""Owner requests, approval cards and Telegram delivery against isolated services."""

from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fakes import FakeProvider
from test_agent_loop import LoopKit, _msg
from test_authz_approvals import _make_approvals
from test_messaging_units import _started_telegram, _tg_button_update, _tg_update
from test_web_tools import FakeCounters, FakeResolver, tools

from aether.agent.tools import describe_full, register_native_tools
from aether.config import AppConfig, AuthzRule, Settings, ToolRoute
from aether.llm.types import ToolCall, Turn, Usage
from aether.tools.grants import BackendHealth, CapabilityGrants
from aether.tools.model import ToolSpec


def call(name, **args):
    return Turn(stop_reason="tool_use", tool_calls=[ToolCall(name, name, args)])


def chat(turns, key=None, *, handler=None, rules=None):
    kit = LoopKit(FakeProvider(turns), rules=rules or [])
    resolver = FakeResolver(key)
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=kit.loop._surfaces,
        capture_box=kit.capture_box,
        web=tools(
            resolver,
            FakeCounters(),
            handler or Mock(side_effect=AssertionError("unexpected request")),
        ),
    )
    return kit, resolver


async def test_search_visibility_tracks_connection():
    kit, resolver = chat([Turn(text="Hello") for _ in range(3)])
    for i, key in enumerate([None, "synthetic", None]):
        resolver.answer = key
        msg = _msg("Can you search the web?")
        msg = replace(msg, message_id=str(i + 1))
        kit.loop.submit_message(msg)
        await kit.loop._tick()
        system, _, offered = kit.loop._providers.for_role("reasoning").calls[-1]
        assert ("web__search" in {tool.name for tool in offered}) == bool(key)
        assert ("web__search" in system) == bool(key)
        assert (kit.tools.resolve("web.search").spec.summary in system) == bool(key)
        assert "Unavailable actions" not in system
        assert "alerts__offer" not in system and "workspace__rewrite" not in system
        assert kit.tools.available("web.search") == bool(key)
        assert "web__fetch" in system
    result = await kit.loop._execute(ToolCall("a", "web_search", {"query": "today"}))
    assert result.is_error and not kit.approvals.created


@pytest.mark.parametrize("typed", [False, True])
async def test_capability_answer_uses_one_call(typed):
    text = "I can read a page you send me. Search is currently disconnected."
    kit, _ = chat([call("message__send", text=text) if typed else Turn(text=text)])
    registry = kit.loop._providers
    registry.for_role = Mock(wraps=registry.for_role)
    kit.loop.submit_message(_msg("can access web?"))
    await kit.loop._tick()
    registry.for_role.assert_called_once_with("reasoning")
    assert len(registry._provider.calls) == 1
    assert kit.connector.sent == [text] and not kit.approvals.created


async def test_clarification_uses_model_question():
    question = "Who should receive the invitation?"
    kit, _ = chat([call("message__ask", question=question)])
    kit.loop.submit_message(_msg("Send the invitation"))
    await kit.loop._tick()
    assert kit.connector.sent == [question] and not kit.approvals.created


@pytest.mark.parametrize(
    "rule,expected", [(None, "ok"), ("approve", "pending"), ("deny", "refused")]
)
async def test_search_authorization(rule, expected):
    requests = []

    def handler(request):
        requests.append(request.url.host)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"title": "News", "url": "https://example.com/news", "content": "Today"}
                ]
            },
        )

    kit, _ = chat(
        [
            call("web__search", query="latest news", _plain="Checking today’s headlines"),
            Turn(text="Done"),
        ],
        "synthetic",
        handler=handler,
        rules=[AuthzRule(tool_pattern="web__search", decision=rule)] if rule else [],
    )
    kit.loop._planner = FakeProvider(
        [Turn(text='{"destination":"conversation","lookup":true,"context":"ordinary","change":""}')]
    )
    kit.loop.submit_message(_msg("What’s in the news today?"))
    await kit.loop._tick()
    assert kit.traces.created[-1]["payload"]["calls"][-1]["status"] == expected
    assert requests == (["api.tavily.com"] if expected == "ok" else [])
    assert len(kit.approvals.created) == int(expected == "pending")


async def test_connected_search_withheld_for_saved_only_question():
    kit, _ = chat([Turn(text="There’s no update in the notes.")], "synthetic")
    await kit.tools.refresh_connections()
    assert kit.tools.available("web.search")
    kit.loop._planner = FakeProvider(
        [
            Turn(
                text='{"destination":"conversation","lookup":false,"context":"ordinary","change":""}'
            )
        ]
    )
    kit.loop.submit_message(_msg("Using only my notes, what’s new today?"))
    await kit.loop._tick()
    system, _, offered = kit.loop._providers.for_role("reasoning").calls[0]
    assert "web__search" not in system
    assert "web__search" not in {tool.name for tool in offered}
    assert not kit.approvals.created


@pytest.mark.integration
async def test_telegram_bound_card_survives_restart(db):
    approvals = await _make_approvals(db)
    item = await approvals.create(
        tool_name="mail__send_message", params={"to": "a@example.invalid"}
    )
    first, _ = await _started_telegram(approvals=approvals, render_full=describe_full)
    await first._on_message(_tg_update("hi"), None)
    await first.present_approval(item.id, "Send?")
    restarted, app = await _started_telegram(approvals=approvals, render_full=describe_full)
    for action in ["read", "deny"]:
        data = f"aether:{action}:{item.id}"
        wrong = _tg_button_update(data, [])
        other = _tg_button_update(data, [])
        other.callback_query.from_user.id = 43
        await restarted._on_button(other, None)
        wrong.callback_query.message.message_id = 999
        await restarted._on_button(wrong, None)
        assert (await approvals.get(item.id)).status == "pending"
        await restarted._on_button(_tg_button_update(data, []), None)
    assert len(app.bot.sent) == 1
    assert (await approvals.get(item.id)).status == "denied"


async def test_render_telegram_authenticated_webhook(monkeypatch, tmp_path):
    from test_messaging_units import FakeTelegramApp

    from aether.agent.loop import SurfaceFanout
    from aether.connectors import build_messaging_connectors
    from aether.main import create_app

    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://sample.onrender.com")
    settings = Settings.without_env_file(telegram_bot_token="synthetic")
    config = AppConfig()
    config.messaging.telegram.enabled = True
    config.messaging.telegram.owner_id = 42
    (connector,) = build_messaging_connectors(settings, config)
    tg = FakeTelegramApp()
    tg.bot.set_webhook = AsyncMock(return_value=True)
    tg.updater.start_polling = AsyncMock()
    tg.update_queue = AsyncMock()
    connector._app_factory = lambda _: tg
    await connector.start()
    tg.updater.start_polling.assert_not_awaited()
    opts = tg.bot.set_webhook.await_args.kwargs
    assert opts["secret_token"] and "synthetic" not in opts["url"]
    path = tmp_path / "fixture.yaml"
    path.write_text("{}")
    app = create_app(settings, config_path=str(path))
    app.state.surfaces = SurfaceFanout([connector])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        for secret in ["wrong", opts["secret_token"]]:
            result = await client.post(
                opts["url"],
                json={"update_id": 1},
                headers={"X-Telegram-Bot-Api-Secret-Token": secret},
            )
            assert result.status_code == (403 if secret == "wrong" else 200)
    tg.update_queue.put.assert_awaited_once()


async def test_reply_usage_counts_only_reasoning():
    kit, _ = chat([Turn(text="Hello", usage=Usage(2, 3))])
    kit.loop._counters = FakeCounters()
    kit.loop.submit_message(_msg("Hi"))
    await kit.loop._tick()
    assert kit.connector.sent == ["Hello"]
    assert kit.loop._counters.bumps[-1][1:] == ("tokens", 5)


@pytest.mark.integration
async def test_expired_card_cannot_be_read(db):
    approvals = await _make_approvals(db)
    item = await approvals.create(tool_name="mail__send_message", params={"to": "test.invalid"})
    connector, app = await _started_telegram(approvals=approvals, render_full=describe_full)
    await connector._on_message(_tg_update("hi"), None)
    await connector.present_approval(item.id, "Send?")
    await db.execute("UPDATE pending_approvals SET expires_at=now() WHERE id=$1", item.id)
    await connector._on_button(_tg_button_update(f"aether:read:{item.id}", []), None)
    assert len(app.bot.sent) == 1


@pytest.mark.integration
async def test_task_card_survives_restart_once(db):
    from aether.authz.audit import AuditLog
    from aether.proactive.store import ProactiveStore

    approvals = await _make_approvals(db)
    store = ProactiveStore(db, approvals._cipher, AuditLog(db))
    task = await store.claim(
        skill="test", key="example", label="Test", opportunity={}, day="2026-12-18"
    )
    first, _ = await _started_telegram(approvals=approvals)
    await first._on_message(_tg_update("hi"), None)
    await first.present_result(task.id, "Test", ("discard",))
    taps = []

    async def discard(item, verb):
        taps.append((item, verb))
        await store.record_feedback(item, "discarded")

    restarted, _ = await _started_telegram(approvals=approvals, task_decisions=discard)
    for _ in range(2):
        await restarted._on_button(_tg_button_update(f"aether:task:discard:{task.id}", []), None)
    assert taps == [(task.id, "discard")]


async def test_telegram_acknowledges_saved_decision_before_action():
    from fakes import FakeApprovals

    approvals = FakeApprovals()
    item = await approvals.create(tool_name="mail__send_message", params={})
    answered, cleared = [], []

    async def run(item_id, decision):
        assert (await approvals.get(item_id)).status == decision
        assert answered == [None] and cleared == [True]

    connector, _ = await _started_telegram(approvals=approvals, decisions=run)
    await connector._on_message(_tg_update("hi"), None)
    await connector.present_approval(item.id, "Send?")
    await connector._on_button(
        _tg_button_update(f"aether:approve:{item.id}", answered, cleared), None
    )
    assert answered == [None] and cleared == [True]


async def test_search_disconnected_while_waiting_for_approval():
    kit, resolver = chat(
        [], "synthetic", rules=[AuthzRule(tool_pattern="web__search", decision="approve")]
    )
    await kit.loop._execute(ToolCall("a", "web__search", {"query": "weather"}))
    (item,) = kit.approvals.created
    resolver.answer = None
    await kit.loop.decide(item.id, "approved")
    assert not kit.tools.available("web.search")
    assert "isn't connected" in kit.connector.sent[-1]


async def test_reply_with_confirmation_can_be_delivered():
    from aether.tools.result import ToolOutcome

    text = "I checked your inbox."
    kit, _ = chat(
        [
            call("tools__load", ids=["mail__list_messages"]),
            call("mail__list_messages"),
            Turn(text=text),
        ]
    )
    kit.add_tool("mail__list_messages", result=ToolOutcome.confirmed("Checked inbox", count=1))
    kit.loop.submit_message(_msg("Check my inbox"))
    await kit.loop._tick()
    assert kit.executed and kit.connector.sent == [text]


async def test_other_tool_rechecks_connection_before_decision():
    kit, _ = chat([])
    kit.add_tool("mail__send_message")
    probe = AsyncMock(return_value=True)
    kit.tools.check_connection("mail.send_message", probe)
    await kit.tools.refresh_connections()
    await kit.loop._execute(ToolCall("a", "mail__send_message", {"to": "owner@example.invalid"}))
    (item,) = kit.approvals.created
    probe.return_value = False
    await kit.loop.decide(item.id, "approved")
    assert not kit.executed and not kit.tools.available("mail.send_message")
    assert "Nothing ran" in kit.connector.sent[-1]


@pytest.mark.parametrize("compact", [False, True])
async def test_dynamic_availability_respects_grants_and_index_budget(compact):
    kit, resolver = chat([])
    for app in ("inventory", "restricted"):
        kit.tools.add_native(
            ToolSpec(f"{app}.read", app, "read", f"Read {app} records.", "Read", backends=(app,)),
            AsyncMock(),
        )
    kit.tools.grants = CapabilityGrants(lambda app: app != "restricted")
    kit.tools.health = BackendHealth(lambda app: app != "inventory")
    await kit.tools.refresh_connections()
    route = ToolRoute("openai", "parameters", index_bytes=512 if compact else 8192)
    index = kit.loop._tool_index([], route)
    assert len(index.encode()) <= route.index_bytes
    assert "restricted" not in index and "inventory__read" not in index
    assert "Read inventory records." not in index
    assert kit.tools.resolve("web.search").spec.summary not in index
    assert "Unavailable actions" not in index
    assert "web__fetch" in index or "tools__search" in index
    assert "web.fetch" in {spec.id for spec in kit.tools.search("web")}
    assert "web.search" not in {spec.id for spec in kit.tools.search("web")}
    assert not kit.tools.load_result(["inventory.read"], set()).accepted
    kit.tools.health = BackendHealth()
    resolver.answer = "synthetic"
    await kit.tools.refresh_connections()
    updated = kit.loop._tool_index([], route)
    assert "Unavailable actions" not in updated
    assert kit.tools.resolve("web.search").spec.summary in updated or "tools__search" in updated
    assert "web.search" in {spec.id for spec in kit.tools.search("web")}
    assert "inventory.read" in {spec.id for spec in kit.tools.search("inventory")}
    assert len(updated.encode()) <= route.index_bytes


async def test_failed_connection_check_blocks_direct_alias_only():
    from aether.connectors.base import UnknownToolError

    kit, _ = chat([])
    kit.add_tool("mail__list_messages")
    kit.add_tool("calendar__list_events")
    probe = AsyncMock(side_effect=[True, RuntimeError("offline")])
    kit.tools.check_connection("mail__list_messages", probe)
    await kit.tools.refresh_connections()
    assert kit.tools.available("mail.list_messages")
    with pytest.raises(UnknownToolError):
        await kit.tools.execute_outcome("mail.list_messages", {})
    assert not kit.tools.available("mail__list_messages")
    assert kit.tools.available("calendar.list_events") and not kit.executed
