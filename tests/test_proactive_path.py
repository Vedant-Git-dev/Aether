"""Commitment reminders: the clock-driven leads, once each.

The path is exercised over small in-memory doubles so the decisions are
visible: when a reminder fired, which lead, how many times. Alert matching
lives in test_alerts.py — the two engines are deliberately apart.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from aether.config import AppConfig, ProactiveConfig
from aether.memory.commitments import OPEN, Commitment
from aether.proactive.path import ProactivePath

NOW = datetime(2026, 11, 3, 6, 16, tzinfo=UTC)


class FakeCommitments:
    def __init__(self, items: list[Commitment]) -> None:
        self.items = items
        self.reads = 0

    async def list_open(self, limit: int = 50) -> list[Commitment]:
        self.reads += 1
        return list(self.items)


def _config(**overrides) -> AppConfig:
    defaults = {}
    defaults.update(overrides)
    return AppConfig(proactive=ProactiveConfig(**defaults))


def _commitment(
    due_at: datetime, *, urgency: int = 2, text: str = "send the invoice"
) -> Commitment:
    return Commitment(
        id=1,
        kind="task",
        status=OPEN,
        text=text,
        due_at=due_at,
        counterparty_identity_id=None,
        source_event_id=None,
        created_at=NOW,
        urgency=urgency,
    )


async def _path(
    *,
    commitments: FakeCommitments | None = None,
    config: AppConfig | None = None,
    clock=None,
) -> ProactivePath:
    path = ProactivePath(
        config=config or _config(),
        commitments=commitments,
        timezone="UTC",
        clock=clock or (lambda: NOW),
    )
    await path.refresh()
    return path


# ---------------------------------------------------------------------------
# reminders
# ---------------------------------------------------------------------------


async def test_a_reminder_fires_once_then_the_overdue_escalation_fires_once() -> None:
    item = _commitment(NOW + timedelta(minutes=10))
    commitments = FakeCommitments([item])
    clock = [NOW]
    path = await _path(commitments=commitments, clock=lambda: clock[0])

    first = await path.tick()
    assert len(first) == 1
    assert first[0].payload["text"] == "send the invoice"
    assert first[0].payload["overdue"] is False
    await path.settle(first, delivered=True)
    assert await path.tick() == []  # the same lead never repeats

    commitments.items[0] = replace(item, due_at=NOW - timedelta(minutes=1))
    clock[0] = NOW + timedelta(hours=1)
    overdue = await path.tick()
    assert len(overdue) == 1
    assert overdue[0].payload["overdue"] is True
    await path.settle(overdue, delivered=True)
    assert await path.tick() == []


async def test_a_lead_whose_turn_failed_comes_back_until_the_attempts_run_out() -> None:
    commitments = FakeCommitments([_commitment(NOW + timedelta(minutes=10))])
    path = await _path(commitments=commitments)

    for _ in range(_config().alerts.max_attempts):
        due = await path.tick()
        assert len(due) == 1
        await path.settle(due, delivered=False)

    assert await path.tick() == []


async def test_reminders_can_be_switched_off() -> None:
    commitments = FakeCommitments([_commitment(NOW + timedelta(minutes=5))])
    path = await _path(commitments=commitments, config=_config(reminders_enabled=False))

    assert await path.tick() == []


async def _reminder_turn(items):
    from fakes import FakeProvider
    from test_agent_loop import LoopKit
    from test_typed_outcomes import _notify

    provider = FakeProvider([_notify("Review the pending deliveries.")])
    kit = LoopKit(provider)
    kit.loop._config.agent.quiet_hours = None
    kit.loop.reparse_quiet_hours()
    path = await _path(commitments=FakeCommitments(items), config=kit.loop._config)
    kit.loop.attach_proactive_path(path)
    return kit, provider, path


async def test_closing_a_commitment_during_generation_withholds_the_stale_batch():
    first = _commitment(NOW + timedelta(minutes=5))
    second = replace(first, id=2, text="Check the second delivery")
    items = [first, second]
    kit, provider, path = await _reminder_turn(items)
    complete = provider.complete

    async def close_during_generation(*args, **kwargs):
        items.remove(first)
        return await complete(*args, **kwargs)

    provider.complete = close_during_generation
    await kit.loop._run_proactive_tick()
    assert not kit.connector.sent
    assert [lead.payload["commitment_id"] for lead in await path.tick()] == [second.id]


async def test_only_due_facts_and_delivery_tools_reach_reminder_generation():
    from unittest.mock import AsyncMock

    from test_agent_loop import _event

    item = _commitment(NOW + timedelta(minutes=5), text="Review the shipment " + "x" * 500)
    kit, provider, path = await _reminder_turn([item])
    kit.add_tool("look_up_unrelated_details")
    kit.context.context.events = [_event(7)]
    kit.loop._config.memory.query_pipeline = True
    kit.loop._query_pipeline = AsyncMock()
    kit.loop._query_pipeline.run.return_value = None
    await kit.loop._run_proactive_tick()
    assert kit.connector.sent == ["Review the pending deliveries."]
    assert not await path.tick()
    kit.loop._query_pipeline.run.assert_not_awaited()
    system, history, specs = provider.calls[0]
    assert {spec.name for spec in specs} == {"message__send", "message__ask"}
    assert "look_up_unrelated_details" not in system
    text = "\n".join(m.text for m in history)
    assert "06:21" in text and "Review the shipment" in text
    assert "[working context]" not in text


async def test_oversized_reminder_batch_does_not_settle_unseen_leads():
    items = [
        replace(_commitment(NOW + timedelta(minutes=5)), id=i, text=f"Parcel #{i:03}")
        for i in range(1, 21)
    ]
    kit, provider, path = await _reminder_turn(items)
    await kit.loop._run_proactive_tick()
    text = "\n".join(m.text for m in provider.calls[0][1])
    seen = {item.id for item in items if item.text in text}
    pending = {lead.payload["commitment_id"] for lead in await path.tick()}
    assert seen and pending and not seen & pending
    assert seen | pending == {item.id for item in items}


async def test_quiet_hours_begin_mid_batch_then_only_the_urgent_lead_can_go():
    from test_typed_outcomes import _notify

    urgent = _commitment(NOW + timedelta(minutes=10), urgency=3, text="Collect the signed permit")
    routine = replace(urgent, id=2, urgency=0, text="File the invoice")
    kit, provider, path = await _reminder_turn([urgent, routine])
    complete = provider.complete

    async def start_quiet_hours(*args, **kwargs):
        kit.loop._config.agent.quiet_hours = "00:00-00:00"
        kit.loop.reparse_quiet_hours()
        return await complete(*args, **kwargs)

    provider.complete = start_quiet_hours
    await kit.loop._run_proactive_tick()
    assert not kit.connector.sent and len(await path.tick()) == 2
    provider.turns.append(_notify("Collect the signed permit."))
    await kit.loop._run_proactive_tick()
    assert kit.connector.sent == ["Collect the signed permit."]
    assert routine.text not in str(provider.calls[-1][1])
    assert [item.payload["text"] for item in await path.tick()] == [routine.text]
    assert not await kit.loop._held_notes.pending()


async def test_unoffered_reminder_tool_never_executes_even_if_requested():
    from aether.llm.types import ToolCall, Turn

    kit, provider, path = await _reminder_turn([_commitment(NOW + timedelta(minutes=5))])
    kit.add_tool("read_private_details")
    provider.turns.insert(
        0, Turn(tool_calls=[ToolCall(id="a", name="read_private_details", arguments={})])
    )
    await kit.loop._run_proactive_tick()
    assert not kit.executed and not kit.connector.approvals_presented
    assert kit.connector.sent == ["Review the pending deliveries."]
    assert not await path.tick()
