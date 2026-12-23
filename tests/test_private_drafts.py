"""Private preparation travels to all bound owner chats, never a group."""

import json
from unittest.mock import AsyncMock

import pytest
from eval_preparation import Simulation
from fakes import FakeProvider, FakeSurfaceConnector
from test_agent_loop import LoopKit
from test_proactive_store import _claim, _make_store

from aether.agent.tools import register_native_tools
from aether.api.routes import _task_status
from aether.llm.types import ToolCall, Turn
from aether.memory.access import at_revision
from aether.origin import WhatsAppOrigin, owner_message, use_origin
from aether.scope import use_scope


def linked():
    kit = LoopKit(None)
    for channel in ("telegram", "discord", "whatsapp"):
        getattr(kit.loop._config.messaging, channel).enabled = True
    kit.connector.approval_destination = [1, 1]
    other = FakeSurfaceConnector("discord")
    other.approval_destination = [1, 23]
    kit.loop._config.messaging.discord.owner_id = 1
    wa = FakeSurfaceConnector("whatsapp")
    wa.identity = WhatsAppOrigin("account", "owner", "owner", 5, 2, 1)
    wa.approval_destination = wa.identity.destination
    wa.sync = AsyncMock()
    wa.sync.authorized.return_value = True
    kit.loop._surfaces.add_connectors([other, wa])
    return kit, other, wa


@pytest.mark.parametrize("target", ["telegram", "discord", "whatsapp"])
async def test_one_private_destination_and_no_fallback(target):
    kit, other, wa = linked()
    fan = kit.loop._surfaces
    keys = {v: k for k, v in fan.draft_channels().items()}
    with use_scope(None):
        assert await fan.deliver_draft(keys[target], "Ready")
        assert [c.name for c in fan.connectors if c.sent] == [target]
        kit.connector.account_binding = ("replacement", "1")
        other.approval_destination = [1, 24]
        wa.sync.authorized.return_value = False
        assert not await fan.deliver_draft(keys[target], "Secret")
        assert all("Secret" not in c.sent for c in fan.connectors)


@pytest.mark.integration
async def test_bound_draft_search_edit_stale_approval_and_delete(db):
    kit, other, _ = linked()
    loop = kit.loop
    scope = loop._surfaces.endpoint(kit.connector)
    store = _make_store(db)
    register_native_tools(
        registry=kit.tools,
        drafts=store,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=loop._surfaces,
        capture_box=kit.capture_box,
    )
    row = await _claim(
        store,
        skill="preparation",
        label="Review connected work",
        key="test",
        day="2030-02-01",
        opportunity={},
    )
    await store.set_plan(
        row.id,
        {
            "chats": [scope.key, loop._surfaces.endpoint(other).key],
            "deliverable": "Private reply",
            "draft_revision": 1,
            "snapshot": "same",
            "summary": "Private summary",
        },
    )
    await store.finish(row.id, "Prepared private work.")
    assert "Private reply" not in _task_status(await store.get(row.id))
    assert await store.mark_delivered(row.id, scope.key)
    assert "1 of 2" in _task_status(await store.get(row.id))
    assert await store.mark_delivered(row.id, loop._surfaces.endpoint(other).key)
    assert "delivered" in _task_status(await store.get(row.id))
    ask = ToolCall("open", "drafts__inspect", {"draft_id": row.id})
    trace = []
    origin = owner_message({"surface": "telegram", "message_ids": ["123"]})
    with use_origin(origin), use_scope(loop._surfaces.endpoint(kit.loop._surfaces.connectors[-1])):
        assert not await store.saved_drafts(
            loop._surfaces.endpoint(kit.loop._surfaces.connectors[-1]).key
        )
        assert "Private reply" not in (await loop._execute(ask, trace=[])).content
    with at_revision(2):
        assert not await store.saved_drafts(scope.key)
    with use_scope(scope), use_origin(origin):
        assert "Private reply" in (await loop._execute(ask, trace=trace)).content
        assert "Private reply" not in str(trace)

        async def change(action, revision, **fields):
            result = await loop._execute(
                ToolCall(
                    "edit",
                    "drafts__change",
                    {"action": action, "revision": revision, "draft_id": row.id, **fields},
                ),
                trace=[],
            )
            if action == "revise":
                assert result.status == "ok", result.content
                return
            assert result.status == "pending", result.content
            return kit.approvals.created[-1]

        delayed = await change("delete", 1)
        await change("revise", 1, draft="Updated reply")
        previous = ToolCall("old", "drafts__inspect", {"draft_id": row.id, "revision": 1})
        assert "Private reply" in (await loop._execute(previous, trace=[])).content
        assert (await store.saved_drafts(loop._surfaces.endpoint(other).key))[0].plan[
            "deliverable"
        ] == "Updated reply"
        delayed.status = "approved"
        await loop._carry_out(delayed)
        assert (await store.get(row.id)).plan["deliverable"] == "Updated reply"
        delete = await change("delete", 2)
        delete.status = "approved"
        await loop._carry_out(delete)
        assert not await store.saved_drafts(scope.key)
        assert (await store.get(row.id)).plan == {"deleted": True, "snapshot": "same"}
    assert not other.sent


async def test_duplicate_sources_suppress_unnecessary_second_review():
    source = ToolCall("a", "email__get_message", {"message_id": "m1"})
    answer = {
        "work": "Prepare",
        "deliverable": "Bring the blueprints.",
        "evidence": ["Please bring the blueprints."],
    }
    provider = FakeProvider(
        [
            Turn(tool_calls=[source]),
            Turn(text=json.dumps(answer)),
            Turn(text=json.dumps(answer)),
            Turn(tool_calls=[source]),
            Turn(text=json.dumps(dict(answer, evidence=["not a quote"]))),
        ]
    )
    sim = Simulation(provider)
    first = await sim.cycle()
    assert (
        first.private_chats == ("owner", "second")
        and "blueprints" in first.notice
        and "blueprints" not in first.summary
    )
    second = await sim.cycle()
    assert second.silent and not second.failed and len(provider.calls) == 5
    sim.skill.channels = lambda: {}
    assert not await sim.skill.detect(None, None, None)


@pytest.mark.integration
@pytest.mark.parametrize("revoked", [False, True])
async def test_worker_delivers_shared_draft_then_stays_quiet_after_restart(db, revoked):
    from datetime import timedelta

    from aether.counters import DailyCounters
    from aether.proactive.budget import Budget
    from aether.proactive.worker import ProactiveWorker

    kit, discord, wa = linked()
    wa.sync.authorized.return_value = not revoked
    fan = kit.loop._surfaces
    read = ToolCall("a", "email__get_message", {"message_id": "m1"})
    answer = {
        "work": "Prepare",
        "deliverable": "Bring the blueprints.",
        "evidence": ["Please bring the blueprints."],
        "follow_up": "Check the next reply.",
    }
    sim = Simulation(
        FakeProvider(
            [
                Turn(tool_calls=[read]),
                Turn(text=json.dumps(answer)),
                Turn(text=json.dumps(answer)),
                Turn(tool_calls=[read]),
                Turn(text=json.dumps(answer)),
            ]
        )
    )
    sim.skill.channels = fan.draft_channels
    store = sim.skill.store = _make_store(db)
    budget = Budget(DailyCounters(db), sim.config.proactive)

    def worker():
        return ProactiveWorker(
            store=store,
            budget=budget,
            config=sim.config,
            skills=[sim.skill],
            executor=sim.kit.loop.execute_tool,
            registry=sim.kit.tools,
            deliver_draft=fan.deliver_draft,
        )

    assert await worker().cycle() == 1
    (row,) = await store.list()
    assert row.status == "done", row.result
    assert kit.connector.sent == discord.sent and len(discord.sent) == 1
    assert "Bring the blueprints." in discord.sent[0]
    assert wa.sent == ([] if revoked else discord.sent)
    assert len(row.plan["delivered"]) == (2 if revoked else 3)
    assert ("2 of 3" if revoked else "delivered to all") in _task_status(row)
    for c in (kit.connector, discord):
        (original,) = await store.saved_drafts(fan.endpoint(c).key)
        assert original.id == row.id
    discord.account_binding = ("replacement", "2")
    assert not await store.saved_drafts(fan.endpoint(discord).key)
    assert await worker().cycle() == 0
    sim.when += timedelta(days=1)
    assert await worker().cycle() == 1
    again = (await store.list())[0]
    assert not again.result and again.plan["follow_up"] == answer["follow_up"]
    assert len(discord.sent) == 1 and not sim.writes


async def test_disabled_chat_is_not_a_private_destination():
    kit, other, wa = linked()
    kit.loop._config.messaging.discord.enabled = False
    fan = kit.loop._surfaces
    assert set(fan.draft_channels().values()) == {"telegram", "whatsapp"}
    assert not await fan.deliver_draft(fan.endpoint(other).key, "Secret")
    assert not other.sent


@pytest.mark.parametrize("new_connection", [False, True])
async def test_background_search_runs_without_chat_or_approval(new_connection):
    query = "river level bulletin"
    search = ToolCall("a", "web__search", {"query": query, "_plain": "Checking river levels"})
    sim = Simulation(
        FakeProvider(
            [
                Turn(tool_calls=[search]),
                Turn(text=json.dumps({"work": "", "deliverable": "", "evidence": []})),
            ]
        )
    )
    sim.public_research()
    if new_connection:
        probe = AsyncMock(return_value=True)
        sim.kit.tools.check_connection("web.search", probe)
        assert not sim.kit.tools.available("web.search")
    outcome = await sim.cycle()
    assert sim.queries == [query] and not sim.kit.approvals.created
    assert not outcome.failed
    if new_connection:
        probe.return_value = False
        assert not await sim.skill.detect(None, None, None)


async def test_no_search_outside_authorized_list_and_no_incomplete_silence():
    search = ToolCall("a", "web__search", {"query": "private details"})
    sim = Simulation(
        FakeProvider(
            [
                Turn(tool_calls=[search]),
                Turn(text=json.dumps({"work": "", "deliverable": "", "evidence": []})),
            ]
        )
    )
    sim.public_research()
    outcome = await sim.cycle()
    assert not sim.queries and not sim.calls and not sim.writes
    assert outcome.failed and not outcome.silent


async def test_due_reassessment_can_use_unchanged_sources_once():
    read = ToolCall("a", "email__get_message", {"message_id": "m1"})
    later = {
        "work": "",
        "deliverable": "",
        "evidence": [],
        "follow_up": "Reassess before the review.",
        "revisit_at": "2026-11-18T10:00:00+05:30",
    }
    now = {
        "work": "Time to prepare",
        "deliverable": "Bring the blueprints.",
        "evidence": ["Please bring the blueprints."],
    }
    sim = Simulation(
        FakeProvider(
            [
                turn
                for output in (later, now, now, now)
                for turn in (Turn(tool_calls=[read]), Turn(text=json.dumps(output)))
            ]
        )
    )
    sim.skill.provider.turns.insert(6, Turn(text=json.dumps(now)))
    assert (await sim.cycle()).silent
    assert (await sim.cycle()).silent
    assert sim.rows[0].plan["revisit_at"] == later["revisit_at"]
    assert "Bring the blueprints." in (await sim.cycle()).notice
    assert (await sim.cycle()).silent
    assert not sim.writes


async def test_real_but_unrelated_quote_cannot_skip_review():
    source = ToolCall("a", "email__get_message", {"message_id": "m1"})
    proposal = {
        "work": "New request",
        "deliverable": "I will bring a projector.",
        "evidence": ["Aurora review"],
    }
    rejected = {"work": "", "deliverable": "", "evidence": []}
    provider = FakeProvider(
        [
            Turn(tool_calls=[source]),
            Turn(text=json.dumps(proposal)),
            Turn(text=json.dumps(rejected)),
        ]
    )
    sim = Simulation(provider)
    result = await sim.cycle()
    assert result.failed and not result.notice and not sim.writes
    assert len(provider.calls) == 3 and not provider.calls[-1][2]
    assert "Please bring the blueprints." in provider.calls[-1][1][0].text


@pytest.mark.integration
async def test_direct_chat_delegation_is_automatic_and_merges_with_panel(db):
    from test_agent_settings import _make_settings

    from aether.agent.settings import Directions, Responsibility

    kit, _, _ = linked()
    settings = _make_settings(db)
    fan = kit.loop._surfaces
    register_native_tools(
        registry=kit.tools,
        directions=settings,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=fan,
        capture_box=kit.capture_box,
    )
    args = {
        "text": "Prepare a comparison on changes.",
        "apps": False,
        "pages": ["https://example.invalid/status"],
    }
    scope = fan.endpoint(kit.connector)
    with (
        use_scope(scope),
        use_origin(owner_message({"surface": "telegram", "message_ids": ["987"]})),
    ):
        panel = Responsibility(text="Another objective", paused=True)
        await settings.set_responsibilities(Directions(items=[panel]))
        trace = []
        attempt = await kit.loop._execute(
            ToolCall("new", "responsibilities__add", args), trace=trace
        )
        assert attempt.status == "ok", attempt.content
        assert not kit.approvals.created and args["text"] not in str(trace)
        assert (await settings.responsibilities()).items == [panel, Responsibility(**args)]
        assert not await settings.add_responsibility(Responsibility(**args))


async def test_next_step_advances_with_same_evidence_and_applies_approved_style():
    read = ToolCall("a", "email__get_message", {"message_id": "m1"})
    first = {
        "work": "Current request",
        "deliverable": "Bring the blueprints.",
        "evidence": ["Please bring the blueprints."],
        "next_steps": ["Prepare a reply for review."],
    }
    next_reply = {
        "work": "Ready to review",
        "deliverable": "I will bring the blueprints.",
        "evidence": ["Please bring the blueprints."],
    }
    sim = Simulation(
        FakeProvider(
            [
                turn
                for output in (first, next_reply)
                for turn in (
                    Turn(tool_calls=[read]),
                    Turn(text=json.dumps(output)),
                    Turn(text=json.dumps(output)),
                )
            ]
        )
    )
    assert (await sim.cycle()).notice
    sim.rows[0].plan.update(draft_revision=2, deliverable="Blueprints, please.")
    assert next_reply["deliverable"] in (await sim.cycle()).notice
    context = json.loads(sim.skill.provider.calls[3][1][0].text)
    assert context["next_steps"] == first["next_steps"] and not sim.rows[0].plan["next_steps"]
    assert context["previous_work"][0]["editorial_example"] == "Blueprints, please."


@pytest.mark.integration
async def test_worker_rechecks_interrupted_lead_after_restart(db):
    from aether.counters import DailyCounters
    from aether.proactive.budget import Budget
    from aether.proactive.worker import ProactiveWorker

    read = ToolCall("a", "email__get_message", {"message_id": "m1"})

    class Interrupted(FakeProvider):
        async def complete(self, *args, **kwargs):
            import asyncio

            if self.calls:
                raise asyncio.CancelledError()
            return await super().complete(*args, **kwargs)

    import asyncio

    sim = Simulation(Interrupted([Turn(tool_calls=[read])]))
    store = sim.skill.store = _make_store(db)
    worker = ProactiveWorker(
        store=store,
        budget=Budget(DailyCounters(db), sim.config.proactive),
        config=sim.config,
        skills=[sim.skill],
        executor=sim.kit.loop.execute_tool,
        registry=sim.kit.tools,
    )
    with pytest.raises(asyncio.CancelledError):
        await worker.cycle()
    assert await store.requeue_running() == 1
    (task,) = await store.pending()
    assert task.plan["leads"][0]["arguments"] == {"message_id": "m1"} and "blueprints" not in str(
        task.plan
    )
    sim.item = "glasses"
    response = Turn(
        text=json.dumps(
            {
                "work": "New evidence",
                "deliverable": "Bring glasses.",
                "evidence": ["Please bring the glasses."],
            }
        )
    )
    sim.skill.provider = FakeProvider([Turn(tool_calls=[read]), response, response])
    assert await worker.cycle() == 1
    assert "interrupted_leads" in sim.skill.provider.calls[0][1][0].text
    assert sim.calls == ["get_message", "get_message"]
    finished = await store.get(task.id)
    assert finished.plan["deliverable"] == "Bring glasses." and "leads" not in finished.plan


async def test_background_work_alone_checks_incoming_mail_without_directions():
    from eval_preparation import incoming_events

    from aether.agent.settings import Directions

    read = ToolCall("read", "email__get_message", {"message_id": "m1"})
    answer = Turn(
        text=json.dumps(
            {
                "work": "Prepare",
                "deliverable": "Bring the blueprints.",
                "evidence": ["Please bring the blueprints."],
                "decision": "",
            }
        )
    )
    sim = Simulation(FakeProvider([Turn(tool_calls=[read]), answer, answer]))
    sim.settings.responsibilities.return_value = Directions(items=[])
    events = incoming_events(sim)
    sim.config.proactive.enabled = False
    assert not await sim.skill.detect_incoming(events)
    sim.config.proactive.enabled = True
    result = await sim.cycle(events)
    assert not result.failed and result.silent and not result.notice
    assert sim.calls == ["get_message"] and not sim.writes
    assert sim.rows[0].plan["deliverable"] == "Bring the blueprints."


async def test_automatic_search_refinement_uses_only_public_terms():
    query = "river level bulletin official updates"
    sim = Simulation(
        FakeProvider(
            [
                Turn(tool_calls=[ToolCall("r", "web__search", {"query": query})]),
                Turn(text=json.dumps({"work": "", "deliverable": "", "evidence": []})),
            ]
        )
    )
    results = sim.public_research()
    results[query] = results["river level bulletin"]
    assert not (await sim.cycle()).failed
    assert sim.queries == [query]


async def test_background_work_includes_mail_without_directions_or_another_switch():
    from eval_preparation import incoming_events

    from aether.agent.settings import Directions

    sim = Simulation(FakeProvider([]))
    sim.settings.responsibilities.return_value = Directions(items=[])
    events = incoming_events(sim)
    sim.config.proactive.enabled = False
    assert not await sim.skill.detect_incoming(events)
    sim.config.proactive.enabled = True
    (task,) = await sim.skill.detect_incoming(events)
    assert task.detail["incoming_messages"][0]["message_id"] == "m1"
    assert await sim.skill.revalidate(task, None, events)
    sim.config.proactive.enabled = False
    assert not await sim.skill.revalidate(task, None, events)
