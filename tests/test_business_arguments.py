from unittest.mock import AsyncMock, Mock

import pytest
from fakes import FakeProvider
from test_agent_loop import LoopKit, _msg
from test_alerts import FakeNotifications, _store
from test_config_store import _manager
from test_native_tools import NativeKit
from test_provider_calendar import FakeCtx
from test_tool_layer import _add_loader, _add_mail

from aether.agent import composer, triage
from aether.alerts.engine import AlertEngine
from aether.alerts.spec import AlertSpec
from aether.config import AppConfig
from aether.llm.types import ToolCall, Turn, WireSpec
from aether.origin import owner_message, use_origin
from aether.providers.google import update_event


@pytest.mark.parametrize(
    "args,field",
    [
        ({}, "count"),
        ({"count": True}, "count"),
        ({"count": 1, "extra": 1}, "extra"),
        ({"count": 1, "_walk_connect": True}, "_walk_connect"),
        ({"count": 1, "enabled": "false"}, "enabled"),
        ({"count": 0}, "count"),
    ],
)
async def test_invalid_before_policy_and_dispatch(args, field):
    kit = LoopKit(FakeProvider([]))
    handler = AsyncMock(return_value="done")
    kit.tools.add_provider(
        WireSpec(
            "mail__write",
            "write",
            {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "minimum": 1},
                    "enabled": {"type": "boolean"},
                },
                "required": ["count"],
            },
        ),
        handler,
        effect="write",
        source="mail",
        auth_mode="oauth",
    )
    policy = kit.loop._policy
    policy.classify = Mock(wraps=policy.classify)
    result = await kit.loop._execute(ToolCall.from_wire("1", "mail__write", args, 0))
    direct = await kit.tools.execute_outcome("mail__write", args)
    assert result.is_error and field in result.content
    assert direct.is_error and field in direct.message
    policy.classify.assert_not_called()
    assert not kit.approvals.created
    handler.assert_not_awaited()


@pytest.mark.parametrize(
    "target,args",
    [("missing", {}), ("memory_search", {"wrong": 1}), ("get_pending_approvals", {"_plain": "x"})],
)
async def test_schedule_checks_child(target, args):
    kit = NativeKit()
    result = await kit.registry.execute_outcome(
        "schedule_action",
        {"label": "test", "tool_name": target, "run_at": "2099-01-01T00:00:00Z", "params": args},
    )
    assert result.is_error and not kit.scheduler.created


async def test_nullable_setting_requires_presence():
    manager, store, live = _manager()
    kit = NativeKit(config_manager=manager)
    args = {"op": "set", "path": "agent.quiet_hours"}
    live.agent.quiet_hours = "22:00-07:00"
    assert (await kit.registry.execute_outcome("set_config", args)).is_error
    assert live.agent.quiet_hours == "22:00-07:00" and not store.upserts
    assert not (await kit.registry.execute_outcome("set_config", {**args, "value": None})).is_error
    assert live.agent.quiet_hours is None


@pytest.mark.integration
async def test_mixed_alert_patch(db):
    store = _store(db)
    engine = AlertEngine(
        config=AppConfig(), store=store, notifications=FakeNotifications(), timezone="UTC"
    )
    kit = NativeKit(alerts=engine)
    with use_origin(owner_message()):
        alert = await store.create(
            spec=AlertSpec(title="first", scope="mail"), origin=owner_message()
        )
        args = {"alert_id": alert.id, "enabled": False}
        for patch in [
            {"scope": "unknown"},
            {"kind": "reminder", "remind_at": "invalid"},
            {"action": {"tool": "get_pending_approvals", "unexpected": True}},
            {"action": {"tool": "memory_search", "params": {"wrong": True}}},
        ]:
            assert (await kit.registry.execute_outcome("update_alert", {**args, **patch})).is_error
            assert (await store.get(alert.id)).status == alert.status
        assert not (
            await kit.registry.execute_outcome("update_alert", {**args, "title": "second"})
        ).is_error
        saved = await store.get(alert.id)
        assert saved.status == "paused" and saved.spec.title == "second"
        result = await kit.registry.execute_outcome(
            "update_alert",
            {"alert_id": alert.id, "enabled": True, "action": {"tool": "get_pending_approvals"}},
        )
        saved = await store.get(alert.id)
        assert not result.is_error and saved.status == "active"
        assert saved.spec.action == {"tool": "get_pending_approvals", "params": {}}


async def test_calendar_range_and_guests():
    ctx = FakeCtx()
    for patch in [
        {"start": "2026-01-02", "end": "2026-01-01", "all_day": True},
        {"attendees": [False]},
    ]:
        result = await update_event(ctx, {"event_id": "e", **patch})
        assert not result["successful"] and not ctx.calls
    await update_event(ctx, {"event_id": "e", "attendees": []})
    await update_event(ctx, {"event_id": "e", "summary": "new"})
    assert ctx.calls[0][2]["json"] == {"attendees": []}
    assert "attendees" not in ctx.calls[1][2]["json"]


@pytest.mark.parametrize(
    "name,args",
    [
        ("tools__load", {"ids": ["mail__read", False]}),
        ("message__send", {"text": True}),
        ("message__ask", {"question": "Which?", "options": [1]}),
    ],
)
async def test_special_calls(name, args):
    provider = FakeProvider([Turn(tool_calls=[ToolCall("x", name, args)]), Turn(text="done")])
    kit = LoopKit(provider)
    _add_loader(kit)
    _add_mail(kit)
    kit.loop.submit_message(_msg("test"))
    await kit.loop._tick()
    call = kit.traces.created[-1]["payload"]["calls"][0]
    assert call["is_error"] and not call.get("terminal") and not call.get("loaded_definitions")


def test_private_triage():
    assert not triage._parse(
        Turn(tool_calls=[ToolCall("x", triage.TRIAGE_TOOL, {"decision": "send", "reason": 42})])
    ).deliver


def test_private_composer():
    assert (
        composer._parse(
            Turn(
                tool_calls=[
                    ToolCall(
                        "x",
                        composer.COMPOSE_TOOL,
                        {"reply": "ok", "resolutions": [{"action": "invalid"}]},
                    )
                ]
            )
        )
        is None
    )


@pytest.mark.parametrize("bad", [None, [], False, ""])
async def test_saved_arguments_need_details(bad):
    from datetime import UTC, datetime

    from aether.scheduler.jobs import ScheduledAction

    kit = LoopKit(None)
    kit.add_tool("memory_search")
    now = datetime.now(UTC)
    payload = {"type": "tool", "tool": "memory_search", "params": bad}
    job = ScheduledAction(1, "digest", now, "pending", payload, now)
    with pytest.raises(RuntimeError):
        await kit.loop.execute_scheduled(job)
    assert not kit.executed and kit.connector.sent
    assert AlertSpec.from_payload({"action": payload}).action["params"] == bad


async def test_approval_rechecks_arguments():
    kit = LoopKit(None)
    handler = AsyncMock(return_value="sent")
    kit.tools.add_provider(
        WireSpec(
            "mail__send",
            "send",
            {"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]},
        ),
        handler,
        effect="write",
        source="mail",
        auth_mode="oauth",
    )
    await kit.loop._execute(ToolCall("1", "mail__send", {"to": "a@example.com"}))
    approval = kit.approvals.created[0]
    approval.params.clear()
    approval.status = "approved"
    await kit.loop.execute_decision(approval.id, "approved")
    handler.assert_not_awaited()
    assert not kit.approvals.executed


async def test_poll_validates_before_contact():
    from test_agent_loop import _poll_host

    kit = LoopKit(None)
    host = _poll_host(kit)
    kit.loop._poll_targets["mail:list_unread:0"][1].args["limit"] = True
    await kit.loop._run_due_polls()
    assert host.calls == [] and kit.events.ingested == []


async def test_preparation_keeps_empty_inputs_and_revision():
    kit = NativeKit()
    target = kit.registry.resolve("get_pending_approvals")
    ready = await kit.registry.prepare(target, {})
    assert ready.arguments == {} and ready.present == frozenset()
    assert ready.definition_revision == target.spec.definition_digest
    assert (await kit.registry.execute_outcome("get_pending_approvals", {"fake": 1})).is_error
    schedule = kit.registry.resolve("schedule_action")
    ready = await kit.registry.prepare(
        schedule,
        {"label": "test", "tool_name": "get_pending_approvals", "run_at": "2099-01-01T00:00:00Z"},
    )
    assert "params" not in ready.present and ready.references["tool"] == target.spec.id


async def test_calendar_rejected_before_approval():
    from test_provider_calendar import CALENDAR_EVENTS, _connection, _runtime

    kit = LoopKit(None)
    endpoint = Mock(side_effect=AssertionError("unexpected request"))
    runtime = _runtime(_connection((CALENDAR_EVENTS,)), kit.tools, endpoint)
    await runtime.register_tools()
    for patch in (
        {"all_day": "false"},
        {"attendees": [{}]},
        {"start": "2026-05-02T12:00:00Z", "end": "2026-05-02T11:00:00Z"},
        {"visibility": "invented"},
    ):
        args = {"event_id": "test", "summary": "update", **patch}
        result = await kit.loop._execute(ToolCall("t", "calendar__update_event", args))
        assert result.is_error and not kit.approvals.created
    endpoint.assert_not_called()


@pytest.mark.parametrize(
    "path,value",
    [
        ("messaging.telegram.enabled", "false"),
        ("agent.max_tool_iterations", True),
        ("contacts.allowlist", [{"handle": "x", "extra": "unknown"}]),
    ],
)
async def test_setting_type_is_checked_before_write(path, value):
    manager, store, _ = _manager()
    kit = NativeKit(config_manager=manager)
    result = await kit.registry.execute_outcome(
        "set_config", {"op": "set", "path": path, "value": value}
    )
    assert result.is_error and not store.upserts


def test_nested_schema_and_open_map():
    from aether.tools.model import ToolSpec

    schema = {
        "type": "object",
        "properties": {
            "tags": {"type": "object", "additionalProperties": {"type": "string"}},
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"record-id": {"type": "integer"}},
                    "required": ["record-id"],
                },
            },
        },
    }
    spec = ToolSpec("sample.write", "sample", "write", "Write", "Write", raw_schema=schema)
    args = {"tags": {"dynamic": "x"}, "rows": [{"record-id": 3}]}
    assert spec.prepare(args).arguments == args
    assert not spec.accepts({"tags": {"dynamic": False}})
    assert not spec.accepts({"rows": [{"record-id": True}]})
    assert not spec.accepts({"rows": [{"record-id": 3, "extra": 1}]})
