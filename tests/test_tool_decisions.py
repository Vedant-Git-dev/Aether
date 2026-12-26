from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from fakes import FakeProvider
from test_agent_loop import LoopKit, _msg

from aether.agent.tools import _declared_spec
from aether.authz.policy import Policy
from aether.config import AuthzRule
from aether.llm.types import ToolCall, Turn, WireSpec
from aether.tools.manifest import manifests
from aether.tools.result import ToolOutcome


def test_reviewed_external_operations():
    external = {
        m.id: _declared_spec(WireSpec(m.legacy, "test")).behavior.mode
        for m in manifests().values()
        if m.risk == "external"
    }
    assert external == {
        "media.view": "live",
        "media.share": "effect",
        "media.generate": "effect",
        "media.edit": "effect",
        "whatsapp.send": "effect",
        "screen.capture": "effect",
    }
    spec = _declared_spec(WireSpec("web_fetch", "test"))
    assert (
        replace(spec, behavior=replace(spec.behavior, mode="live")).definition_digest
        != spec.definition_digest
    )
    with pytest.raises(ValueError):
        replace(spec, effect="destructive")


@pytest.mark.parametrize("mode,reads,claims", [("reuse", 1, 0), ("live", 2, 0), ("effect", 1, 1)])
async def test_external_alias_batch(mode, reads, claims):
    from aether.tools.model import ToolBehavior

    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall("a", "probe__check", {}),
                    ToolCall("b", "other", {"_plain": "Again"}),
                ]
            ),
            Turn(text="Finished."),
        ]
    )
    kit = LoopKit(provider)
    handler = AsyncMock(
        return_value=ToolOutcome.confirmed("Done", ref="ok") if claims else ToolOutcome.ok("Seen")
    )
    spec = replace(
        _declared_spec(WireSpec("probe__check", "test")),
        aliases=("other",),
        decision="allow",
        core=True,
        behavior=ToolBehavior(mode),
    )
    kit.tools.add_native(spec, handler)
    kit.approvals.claim_allowed = AsyncMock(return_value=None)
    kit.loop.submit_message(_msg("check"))
    await kit.loop._tick()
    assert handler.await_count == reads
    assert kit.approvals.claim_allowed.await_count == claims
    assert kit.connector.sent == (
        ["Did you want me to do that a second time?"] if claims else ["Finished."]
    )


async def test_denial_beats_effect_repeat():
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall(i, "probe__change", {}) for i in ("a", "b")]),
            Turn(text="Stopped."),
        ]
    )
    kit = LoopKit(provider)

    async def change(params):
        kit.loop._policy = Policy([AuthzRule(tool_pattern="probe", decision="deny")])
        return ToolOutcome.confirmed("Done", ref="receipt")

    kit.tools.add_native(
        replace(_declared_spec(WireSpec("probe__change", "test")), decision="allow", core=True),
        change,
    )
    kit.loop.submit_message(_msg("change"))
    await kit.loop._tick()
    assert kit.connector.sent == ["Stopped."]
    assert "denied" in provider.calls[-1][1][-1].blocks[-1].content


@pytest.mark.parametrize(
    "change",
    [
        "deny",
        "approve",
        "disconnect",
        "account",
        "definition",
        "live",
        "refresh",
        "partial",
        "failure",
        "expired",
        "cursor",
        "reuse",
    ],
)
async def test_provider_rechecks_before_reuse(change, monkeypatch):
    from test_tool_layer import _add_loader

    from aether.tools.model import ToolBehavior

    first = ToolCall("first", "catalog__probe")
    again = ToolCall(
        "again", "catalog.probe", {"result_refresh": True} if change == "refresh" else {}
    )
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": [first.name]})]),
            Turn(tool_calls=[first]),
            Turn(tool_calls=[again]),
            Turn(text="Finished."),
        ]
    )
    kit = LoopKit(provider)
    _add_loader(kit)
    reads = []

    def register(account="primary", revision="1"):
        kit.tools.add_provider(
            WireSpec("catalog__probe", "probe"),
            handler,
            source="catalog",
            account=account,
            revision=revision,
            effect="read",
            auth_mode="oauth",
            behavior=ToolBehavior("live" if change == "live" else "reuse"),
        )

    async def handler(args):
        reads.append(args)
        if len(reads) > 1:
            return ToolOutcome.ok("fresh")
        if change in ("deny", "approve"):
            kit.loop._policy = Policy([AuthzRule(tool_pattern="catalog", decision=change)])
        if change in ("account", "definition"):
            kit.tools.drop_app("catalog")
            register(
                "other" if change == "account" else "primary",
                "2" if change == "definition" else "1",
            )
        if change == "disconnect":
            kit.tools.resolve(first.name).connected = False
        if change == "failure":
            return ToolOutcome.error("failure")
        if change == "partial":
            return ToolOutcome("ok", "part", truncated=True)
        if change == "cursor":
            return ToolOutcome("ok", "part", cursor="more")
        return ToolOutcome.ok("original")

    register()
    if change == "expired":
        kit.loop._config.agent.result_lifetime_seconds = 1e-12
    kit.loop.submit_message(_msg("check"))
    await kit.loop._tick()
    result = next(m for m in reversed(provider.calls[-1][1]) if m.role == "tool").blocks[-1]
    if change in ("deny", "approve", "disconnect", "account", "definition"):
        assert len(reads) == 1 and "original" not in result.content and result.status != "ok"
        assert bool(kit.approvals.created) == (change == "approve")
    else:
        assert len(reads) == (1 if change == "reuse" else 2)
        assert result.content == ("original" if change == "reuse" else "fresh")


async def test_unreviewed_remote_cannot_become_a_read():
    from types import SimpleNamespace

    from aether.proactive.worker import read_only

    kit = LoopKit(None, rules=[AuthzRule(tool_pattern="remote", decision="allow")])
    host = SimpleNamespace(
        tool_specs=lambda: [WireSpec("remote__read", "read only")], call_outcome=AsyncMock()
    )
    kit.tools.attach_mcp(host)
    kit.tools.sync_mcp_tools()
    call = ToolCall("a", "remote__read")
    spec = kit.tools.resolve(call.name).spec
    assert spec.behavior.protected and spec.behavior.retention == "none"
    assert (await read_only(kit.loop.execute_tool, kit.tools)(call)).status == "refused"
    assert (await kit.loop.execute_tool(call)).status == "pending"
    host.call_outcome.assert_not_awaited()


async def test_background_requires_reviewed_behavior_and_current_switch():
    from aether.proactive.worker import read_only

    kit = LoopKit(None)
    config = kit.loop._config
    handler = AsyncMock(return_value=ToolOutcome.ok("Fresh"))
    spec = _declared_spec(WireSpec("web_fetch", "test"))
    kit.tools.add_native(spec, handler)
    guarded = read_only(kit.loop.execute_tool, kit.tools, config)
    call = ToolCall("r", "web_fetch")
    config.proactive.enabled = False
    assert (await guarded(call)).status == "refused"
    config.proactive.enabled = True
    assert (await guarded(call)).status == "ok"
    kit.tools.resolve(call.name).connected = False
    assert (await guarded(call)).status == "refused"
    assert handler.await_count == 1


@pytest.mark.integration
@pytest.mark.parametrize("confirmed", [True, False])
async def test_provider_effect_receipt_and_uncertain_replay(db, confirmed):
    from test_authz_approvals import _make_approvals

    from aether.origin import owner_message, use_origin

    kit = LoopKit(None, rules=[AuthzRule(tool_pattern="catalog", decision="allow")])
    kit.loop._approvals = await _make_approvals(db)
    handler = AsyncMock(
        return_value=ToolOutcome.confirmed("Done", ref="receipt")
        if confirmed
        else ToolOutcome.ok("No receipt")
    )
    kit.tools.add_provider(
        WireSpec("catalog__change", "change"),
        handler,
        source="catalog",
        account="primary",
        effect="write",
        auth_mode="oauth",
    )
    with use_origin(owner_message({"message_ids": ["first"]})):
        for name in ("catalog__change", "catalog.change"):
            result = await kit.loop.execute_tool(ToolCall(name, name))
            assert result.status == ("ok" if confirmed else "uncertain")
    with use_origin(owner_message({"message_ids": ["second"]})):
        await kit.loop.execute_tool(ToolCall("new", "catalog__change"))
    assert handler.await_count == (2 if confirmed else 1)
    assert await db.fetchval("SELECT count(*) FROM write_operations") == handler.await_count
    assert not await db.fetchval("SELECT count(*) FROM work_evidence")


@pytest.mark.integration
async def test_approved_lookup_exception_is_not_an_uncertain_write(db):
    from test_authz_approvals import _make_approvals

    kit = LoopKit(None, rules=[AuthzRule(tool_pattern="catalog", decision="approve")])
    kit.loop._approvals = await _make_approvals(db)
    handler = AsyncMock(side_effect=RuntimeError("private-marker"))
    kit.tools.add_provider(
        WireSpec("catalog__probe", "probe"),
        handler,
        source="catalog",
        account="primary",
        effect="read",
        auth_mode="oauth",
    )
    result = await kit.loop.execute_tool(ToolCall("a", "catalog__probe"))
    assert result.status == "pending" and handler.await_count == 0
    assert not await db.fetchval("SELECT count(*) FROM write_operations")
    again = await kit.loop.execute_tool(ToolCall("b", "catalog.probe"))
    assert again.pending_ref == result.pending_ref
    await kit.loop.decide(result.pending_ref, "approve")
    assert handler.await_count == 1
    assert not await kit.loop._approvals.unresolved_writes()
    assert "private-marker" not in repr(kit.connector.sent)


async def test_resume_preserves_effect_protection():
    from test_turn_hygiene import FlakyProvider, _due_now, _rate_limited

    provider = FlakyProvider(
        [
            Turn(tool_calls=[ToolCall("one", "send_chat_message", {"text": "once"})]),
            Turn(tool_calls=[ToolCall("two", "native.send_chat_message", {"text": "once"})]),
            Turn(text="done"),
        ],
        [None, _rate_limited()],
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("send once"))
    await kit.loop._tick()
    _due_now(kit)
    await kit.loop._tick()
    assert kit.connector.sent.count("once") == 1
    assert kit.connector.sent[-1] == "Did you want me to do that a second time?"


@pytest.mark.integration
async def test_approved_observation_recovery_is_single_use(db):
    from test_authz_approvals import _make_approvals

    from aether.authz.approvals import APPROVED, FAILED

    kit = LoopKit(None, rules=[AuthzRule(tool_pattern="catalog", decision="approve")])
    store = kit.loop._approvals = await _make_approvals(db)
    handler = AsyncMock(return_value=ToolOutcome.ok("fresh"))
    kit.tools.add_provider(
        WireSpec("catalog__probe", "probe"),
        handler,
        source="catalog",
        account="primary",
        effect="read",
        auth_mode="oauth",
    )
    result = await kit.loop.execute_tool(ToolCall("a", "catalog__probe"))
    card = await store.decide(result.pending_ref, APPROVED)
    assert await store.recover() == ([card.id], 0)
    assert await store.claim(card, card.review)
    assert await store.recover() == ([], 0)
    assert (await store.get(card.id)).status == FAILED
    await kit.loop.execute_decision(card.id, APPROVED)
    handler.assert_not_awaited()
    assert not await db.fetchval("SELECT count(*) FROM write_operations")


def test_reconnected_schema_shapes_never_carry_over_constraints():
    from aether.tools.model import model_from_schema

    shape = {"properties": {"quantity": {"type": "integer"}}, "required": ["quantity"]}
    model = model_from_schema("catalog.order", shape)
    assert model_from_schema("catalog.order", shape) is model
    assert model_from_schema("catalog.order", dict(shape, required=[])) is not model
    assert (
        model_from_schema("catalog.order", dict(shape, properties={"quantity": {"type": "string"}}))
        is not model
    )
