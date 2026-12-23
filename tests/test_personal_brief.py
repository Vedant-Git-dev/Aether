"""Personal-agent behavior without credentials, a remote model or external writes."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fakes import FakeProvider
from test_agent_loop import LoopKit, _msg
from test_api_routes import _app, _client
from test_views import _event, _index

from aether.agent.loop import _connector_evidence
from aether.agent.planning import plan_request
from aether.llm.types import Message, ToolCall, ToolResult, Turn, WireSpec
from aether.memory.access import LEGACY
from aether.memory.commitments import Commitment
from aether.memory.lexical import LexicalIndex
from aether.memory.pipeline import QueryPipeline
from aether.memory.verify import _number_supported
from aether.memory.views import Views
from aether.providers.types import ToolDefinition
from aether.scope import use_scope
from aether.skills import FollowupsSkill
from aether.tools.result import ToolOutcome

NOW = datetime(2026, 12, 22, 10, tzinfo=UTC)


def personal():
    index = _index(
        *[
            _event(i, urgency=2 if i == 1 else 0, summary="Same urgent source", occurred_at=NOW)
            for i in range(1, 10)
        ]
    )
    index.get(9).meta["scope"] = "other room"
    rows = [
        Commitment(
            i,
            "awaiting_reply" if i == 8 else "promise",
            "open",
            f"Marker number {i}",
            NOW + timedelta(hours=i - 2) if i != 8 else None,
            None,
            i,
            NOW - timedelta(days=2),
        )
        for i in reversed(range(1, 10))
    ]
    views = Views(index, SimpleNamespace(list_open=AsyncMock(return_value=rows)), timezone="UTC")
    return index, rows, views


async def test_priorities_include_waiting_without_repeating_the_urgent_source():
    index, _, views = personal()
    pipe = QueryPipeline(index=index, lexical=LexicalIndex(), views=views, timezone="UTC")
    with use_scope(None):
        selected = await views.priorities(now=NOW)
        assert [item.id for item in selected] == [1, 2, 3, 4, 5, 8]
        result = await pipe.run("Give me my morning brief", now=NOW, force_attention=True)
        assert "overdue" in result.block and "waiting on someone else" in result.block
        assert "Same urgent source" not in result.block and "nothing urgent" not in result.block
        assert result.packed.chunks_by_event[1][0] in result.block
        assert "Marker number 9" not in result.block
        result = await pipe.run("What are my open promises?", now=NOW, include_commitments=True)
        assert "Marker number 1" in result.block
        for request in (
            "Who still owes me a reply?",
            "Who hasn't responded?",
            "What am I waiting for?",
        ):
            assert (
                "waiting on someone else: Marker number 8"
                in (await pipe.run(request, now=NOW, include_commitments=True)).block
            )
        assert "Marker number" not in (await pipe.run("What is the weather?", now=NOW)).block


async def test_saved_only_never_offers_connector_tools():
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("1", "email__list_messages", {})]),
            Turn(text="Nothing else to add."),
        ]
    )
    kit = LoopKit(provider)
    fetch = AsyncMock()
    kit.tools.add_provider(
        WireSpec(
            name="email__list_messages",
            description="List messages",
            input_schema={"type": "object", "properties": {}},
        ),
        fetch,
        effect="read",
        source="gmail",
        auth_mode="oauth",
    )
    kit.loop._planner = FakeProvider(
        [
            Turn(
                text='{"context":"priorities","destination":"conversation","lookup":false,"change":""}'
            )
        ]
    )
    kit.loop.submit_message(_msg("My priorities? Only use my saved tasks."))
    await kit.loop._tick()
    assert provider.calls
    assert not any(
        t.name == "email__list_messages" for _, _, tools in provider.calls for t in tools
    )
    fetch.assert_not_awaited()


async def test_chat_draft_blocks_even_a_proposed_document_write():
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("1", "docs__create_document", {"title": "Draft"})]),
            Turn(text="Dear Sam, I will bring the plans."),
        ]
    )
    kit = LoopKit(provider)
    kit.loop._planner = FakeProvider(
        [Turn(text='{"context":"ordinary","destination":"conversation","lookup":true,"change":""}')]
    )
    create = AsyncMock()
    kit.tools.add_provider(
        WireSpec(
            name="docs__create_document",
            description="Create document",
            input_schema={"type": "object", "properties": {"title": {"type": "string"}}},
        ),
        create,
        effect="write",
        source="docs",
        auth_mode="oauth",
    )
    kit.loop.submit_message(_msg("Write a note here saying I'll bring the plans."))
    await kit.loop._tick()
    assert "This is a read-only request" in provider.calls[0][0]
    assert not kit.approvals.created
    create.assert_not_awaited()


def test_only_successful_visible_read_fields_support_answers():
    tool = ToolDefinition(
        "inspect", "Look up", "read", {}, AsyncMock(), content_paths=(("rows", "content"),)
    )
    result = tool.outcome(
        {"successful": True, "data": {"rows": [{"content": "Price 8400 EUR", "id": 9000}]}}
    )
    payload = result.message
    read = ToolResult("a", "inspect", payload, outcome=result)
    write = ToolResult("b", "modify", payload, outcome=ToolOutcome.confirmed(payload, id=2))
    error = ToolResult("c", "inspect", payload, is_error=True)
    cut = ToolResult(
        "d",
        "inspect",
        payload,
        outcome=ToolOutcome("ok", payload, truncated=True, observations=result.observations),
    )
    assert _connector_evidence([Message("tool", [read, write, error, cut])]) == "Price 8400 EUR"
    assert not _connector_evidence([Message.tool_results([read]), Message.user(payload)])


async def test_panel_uses_only_visible_sources_and_rechecks_access():
    path = "/api/tasks/priorities"
    headers = {"x-aether-token": "secret"}
    _, _, views = personal()
    access = AsyncMock()
    access.read.return_value = (0, LEGACY)
    access.current.return_value = True
    app = _app(memory_control=SimpleNamespace(access=access))
    app.state.views = views
    async with _client(app) as client:
        assert (await client.get(path)).status_code == 401
        response = await client.get(path, headers=headers)
        assert response.headers["cache-control"] == "no-store"
        rows = response.json()["items"]
        assert rows[0]["overdue"] and rows[-1]["waiting"] and "Marker number 9" not in response.text
        access.current.return_value = False
        assert (await client.get(path, headers=headers)).status_code == 409
        access.read.return_value = (1, LEGACY.model_copy(update={"private": True}))
        assert (await client.get(path, headers=headers)).json() == {"paused": True, "items": []}


async def test_waiting_check_requires_current_source_and_the_right_local_day():
    index, rows, views = personal()
    with use_scope(None):

        async def check(now=NOW):
            return await views.waiting_review(connected=["gmail"], now=now)

        assert not await check(NOW.replace(hour=8))
        assert not await check(NOW + timedelta(days=1))
        assert not await views.waiting_review(connected=[], now=NOW)
        assert await check() == ("2026-12-22", 8)
        skill = FollowupsSkill(waiting=check)
        events = AsyncMock()
        events.open_promises.return_value = []
        (opp,) = await skill.detect(None, events, None)
        assert "Marker" not in str(opp) and await skill.revalidate(opp, None, events)
        index.get(8).meta["imported"] = True
        assert not await check()
        index.get(8).meta.clear()
        rows[1].due_at = NOW
        assert not await check()
        rows.pop(1)
        assert not await skill.revalidate(opp, None, events)


async def test_malformed_plan_never_enables_connectors():
    provider = FakeProvider([Turn(text='{"context":"ordinary","scope":"all"}')])
    plan, _ = await plan_request(provider, "Take a look", timeout=1)
    assert plan.scope == "saved" and plan.unavailable


async def test_permission_cannot_be_inferred_from_a_fabricated_instruction():
    provider = FakeProvider(
        [
            Turn(
                text='{"context":"ordinary","destination":"external","lookup":true,"change":"send this"}'
            ),
            Turn(
                text='{"context":"commitments","destination":"external","lookup":true,"change":"envoie"}'
            ),
        ]
    )
    plan, _ = await plan_request(provider, "Review my document", timeout=1)
    assert plan.scope == "read"
    plan, _ = await plan_request(provider, "envoie le document", timeout=1)
    assert plan.scope == "normal" and plan.context == "ordinary"


async def test_conversation_destination_overrides_proposed_change():
    provider = FakeProvider(
        [
            Turn(
                text='{"context":"ordinary","destination":"conversation","lookup":true,"change":"publish"}'
            )
        ]
    )
    plan, _ = await plan_request(provider, "Explain how to publish", timeout=1)
    assert plan.scope == "read" and not plan.unavailable


def test_numeric_evidence_uses_only_valid_grouping_not_substrings_or_rounded_values():
    assert _number_supported("12,345,678.90", "Total: 12345678.90")
    assert _number_supported("5123", "Volume: 5,123")
    for claim in ("5,12,3", "51.23", "512", "05123", "5,123.00", "5,124"):
        assert not _number_supported(claim, "Volume: 5123")
