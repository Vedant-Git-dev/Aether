"""Scheduler tests.

Unit: process_due / the worker against a fake store.
Integration: real Postgres — persistence at creation, atomic claims,
restart survival (the point of writing actions to the database at all).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeSchedStore

from aether.authz.audit import AuditLog
from aether.memory.crypto import Cipher, generate_key_b64
from aether.scheduler import DONE, FAILED, PENDING, RUNNING, Scheduler, SchedulerWorker, process_due
from aether.scheduler.jobs import ScheduledAction


def _action(action_id: int, *, due: bool = True, label: str = "ping") -> ScheduledAction:
    now = datetime.now(UTC)
    when = now - timedelta(minutes=1) if due else now + timedelta(hours=1)
    return ScheduledAction(
        id=action_id,
        label=label,
        run_at=when,
        status=PENDING,
        payload={"type": "tool", "tool": "mail__list_messages", "params": {}},
        created_at=datetime.now(UTC),
    )


# ---------------------------------------------------------------------------
# unit: process_due + the worker, against the fake store
# ---------------------------------------------------------------------------


async def test_process_due_runs_and_marks_done() -> None:
    store = FakeSchedStore([_action(1), _action(2, due=False)])
    ran: list[int] = []

    async def run(action: ScheduledAction) -> str:
        ran.append(action.id)
        return f"result of {action.id}"

    count = await process_due(store, run)
    assert count == 1  # only the due one
    assert ran == [1]
    assert store.marks == [(1, DONE)]
    assert store.actions[0].status == DONE
    # the future action is untouched
    assert store.actions[1].status == PENDING


async def test_process_due_records_failures_without_stopping() -> None:
    store = FakeSchedStore([_action(1), _action(2, label="boom")])
    seen: list[int] = []

    async def run(action: ScheduledAction) -> str:
        seen.append(action.id)
        if action.label == "boom":
            raise RuntimeError("the connector exploded")
        return "ok"

    count = await process_due(store, run)
    assert count == 2  # the failure didn't stop the second action
    assert seen == [1, 2]
    assert store.marks == [(1, DONE), (2, FAILED)]
    assert store.actions[1].status == FAILED


async def test_the_worker_loops_until_stopped() -> None:
    store = FakeSchedStore([_action(1)])
    ran: list[int] = []

    async def run(action: ScheduledAction) -> str:
        ran.append(action.id)
        return "done"

    worker = SchedulerWorker(store, run, interval=0.05)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not store.marks and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert store.marks == [(1, DONE)]
        assert ran == [1]
    finally:
        await worker.stop()

    # stopped: a newly due action is never picked up
    store.actions.append(_action(2))
    await asyncio.sleep(0.2)
    assert ran == [1]


# ---------------------------------------------------------------------------
# integration: the real store
# ---------------------------------------------------------------------------


def _make_scheduler(db) -> Scheduler:
    return Scheduler(db, Cipher.from_b64(generate_key_b64()), AuditLog(db))


@pytest.mark.integration
async def test_create_persists_at_creation_time_encrypted(db) -> None:
    scheduler = _make_scheduler(db)
    when = datetime.now(UTC) + timedelta(hours=6)
    action = await scheduler.create(
        label="send the file",
        run_at=when,
        payload={
            "type": "tool",
            "tool": "telegram__send_file",
            "params": {"path": "report.pdf", "secret note": "for alice only"},
        },
    )
    assert action.id > 0
    assert action.status == PENDING

    # on disk: ciphertext, not the payload
    raw = await db.fetchval("SELECT payload_enc FROM scheduled_actions WHERE id = $1", action.id)
    assert b"for alice only" not in raw

    # and the read path decrypts it back
    fetched = await scheduler.get(action.id)
    assert fetched is not None
    assert fetched.payload["params"]["secret note"] == "for alice only"
    assert fetched.run_at == when


@pytest.mark.integration
async def test_claim_due_is_atomic_and_selective(db) -> None:
    scheduler = _make_scheduler(db)
    due = await scheduler.create(
        label="due now",
        run_at=datetime.now(UTC) - timedelta(minutes=5),
        payload={"x": 1, "target_revision": "fake"},
    )
    later = await scheduler.create(
        label="later",
        run_at=datetime.now(UTC) + timedelta(hours=1),
        payload={"x": 2, "target_revision": "fake"},
    )

    claimed = await scheduler.claim_due()
    assert [a.id for a in claimed] == [due.id]
    assert claimed[0].status == RUNNING

    # the claim was the transition: a second claim gets nothing, the
    # future row was never touched
    assert await scheduler.claim_due() == []
    untouched = await scheduler.get(later.id)
    assert untouched.status == PENDING


@pytest.mark.integration
async def test_process_due_completes_and_fails_over_the_db(db) -> None:
    scheduler = _make_scheduler(db)
    ok = await scheduler.create(
        label="ok",
        run_at=datetime.now(UTC) - timedelta(minutes=1),
        payload={"n": 1, "target_revision": "fake"},
    )
    bad = await scheduler.create(
        label="bad",
        run_at=datetime.now(UTC) - timedelta(minutes=1),
        payload={"n": 2, "target_revision": "fake"},
    )

    async def run(action: ScheduledAction) -> str:
        if action.label == "bad":
            raise RuntimeError("tool refused")
        return "the result"

    assert await process_due(scheduler, run) == 2
    done = await scheduler.get(ok.id)
    failed = await scheduler.get(bad.id)
    assert done.status == DONE
    assert done.payload == {
        "n": 1,
        "target_revision": "fake",
    }  # decrypted on the way out of the claim
    assert failed.status == FAILED

    digest = await db.fetchval("SELECT result_digest FROM scheduled_actions WHERE id = $1", ok.id)
    assert digest == hashlib.sha256(b"the result").hexdigest()[:16]
    failed_digest = await db.fetchval(
        "SELECT result_digest FROM scheduled_actions WHERE id = $1", bad.id
    )
    assert failed_digest == hashlib.sha256(b"tool refused").hexdigest()[:16]
    assert "refused" not in (failed_digest or "")


@pytest.mark.integration
async def test_overdue_pending_survives_a_restart(db) -> None:
    """Missed work remains available without automatic dispatch."""
    first = _make_scheduler(db)
    await first.create(
        label="send while I was down",
        run_at=datetime.now(UTC) - timedelta(minutes=30),
        payload={"type": "tool", "tool": "mail__send_message", "params": {"to": "me"}},
    )

    # "restart": nothing carries over but the database
    second = Scheduler(db, first._cipher, AuditLog(db))
    overdue = await second.overdue_pending()
    assert [a.label for a in overdue] == ["send while I was down"]

    from test_agent_loop import LoopKit

    kit = LoopKit(None)
    kit.add_tool("mail__send_message")
    assert await process_due(second, kit.loop.execute_scheduled) == 1
    assert not kit.executed and len(kit.connector.approvals_presented) == 1
    assert (await second.list())[0].status == "waiting"
    assert await second.overdue_pending() == []


@pytest.mark.parametrize(
    ("status", "state"),
    [("pending", "waiting"), ("uncertain", "uncertain"), ("partial", "partial"), ("empty", DONE)],
)
async def test_job_preserves_unsettled_results(status, state):
    from aether.llm.types import ToolResult

    store = FakeSchedStore([_action(1)])

    async def run(action):
        return ToolResult("a", "example", "response", status=status)

    await process_due(store, run)
    assert store.marks == [(1, state)]
    assert await process_due(store, run) == 0


@pytest.mark.integration
async def test_waiting_job_survives_restart_without_replay(db):
    from aether.tools.result import ToolOutcome

    scheduler = _make_scheduler(db)
    job = await scheduler.create(
        label="waiting", run_at=datetime.now(UTC), payload={"target_revision": "fake"}
    )

    async def run(action):
        return ToolOutcome.pending("Waiting.", 9)

    await process_due(scheduler, run)
    restarted = Scheduler(db, scheduler._cipher, AuditLog(db))
    assert (await restarted.get(job.id)).status == "waiting"
    assert await restarted.claim_due() == []


@pytest.mark.integration
@pytest.mark.parametrize("cancel", [True, False])
async def test_due_approval_tracks_cancellation(db, cancel):
    from test_authz_approvals import _review_kit

    from aether.agent.traces import Traces
    from aether.origin import owner_message

    kit, _, _, writes = await _review_kit(db)
    kit.loop._traces = Traces(db, kit.loop._approvals._cipher)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    scheduler = Scheduler(db, Cipher.from_b64(generate_key_b64()), AuditLog(db), clock=lambda: now)
    target = kit.tools.resolve("gmail__send_email")
    job = await scheduler.create(
        label="Mail",
        run_at=now + timedelta(hours=1),
        payload={
            "type": "tool",
            "tool": "gmail__send_email",
            "target_revision": target.spec.definition_digest,
            "params": {"to": "to@example.invalid", "subject": "Hello", "body": "Test"},
        },
    )
    assert await process_due(scheduler, kit.loop.execute_scheduled) == 0
    now = job.run_at
    assert await process_due(scheduler, kit.loop.execute_scheduled) == 1
    row = await scheduler.get(job.id)
    assert row.status == "waiting" and row.approval_id
    await kit.loop._approvals.decide(row.approval_id, "approved")
    if cancel:
        assert (await scheduler.cancel(row.ref, owner_message())).receipt["changed"]
    for _ in range(2):
        await kit.loop.execute_decision(row.approval_id, "approved")
    assert len(writes) == int(not cancel)
    finished = await scheduler.get(job.id)
    assert finished.status == ("cancelled" if cancel else "done")
    if not cancel:
        from test_api_routes import _app, _client

        from aether.agent.tools import plain_replay

        carry = (await kit.loop._traces.recent())[0]
        assert carry.payload["operation_id"] == finished.operation_id
        assert carry.payload["receipt"]["ref"] == "meeting"
        assert (
            await db.fetchval(
                "SELECT outcome FROM audit_log WHERE seq=$1", carry.payload["audit_seq"]
            )
            == "executed after approval"
        )
        assert (
            await db.fetchval(
                "SELECT params_digest FROM audit_log WHERE seq=$1", carry.payload["audit_seq"]
            )
            == carry.payload["audit_digest"]
        )
        assert "ran as approved" in plain_replay(carry)
        async with _client(_app(None, traces=kit.loop._traces)) as client:
            response = await client.get(f"/api/traces/{carry.id}", params={"token": "secret"})
        assert response.json()["payload"]["result"] == "Completed."
        assert "meeting" not in response.text


@pytest.mark.integration
async def test_claim_and_cancel_have_one_winner(db):
    from aether.origin import owner_message

    scheduler = _make_scheduler(db)
    job = await scheduler.create(
        label="Due", run_at=datetime.now(UTC), payload={"target_revision": "fake"}
    )
    barrier = asyncio.Barrier(3)

    async def cancel():
        await barrier.wait()
        return await scheduler.cancel(job.ref, owner_message())

    async def claim():
        await barrier.wait()
        return await scheduler.claim_due()

    claimed, first, second = await asyncio.gather(claim(), cancel(), cancel())
    if claimed:
        assert len(claimed) == 1
        assert first.data["underway"] and second.data["underway"]
    else:
        assert first.receipt["changed"] != second.receipt["changed"]
    assert not await Scheduler(db, scheduler._cipher, AuditLog(db)).claim_due()


@pytest.mark.integration
async def test_revoked_target_cannot_dispatch(db):
    from test_agent_loop import LoopKit

    kit = LoopKit(None)
    kit.add_tool("note_entity", result="noted")
    scheduler = _make_scheduler(db)
    job = await scheduler.create(
        label="Revoked",
        run_at=datetime.now(UTC),
        payload={"type": "tool", "tool": "note_entity", "target_revision": "old", "params": {}},
    )
    await process_due(scheduler, kit.loop.execute_scheduled)
    assert not kit.executed
    assert (await scheduler.get(job.id)).status == FAILED


@pytest.mark.integration
@pytest.mark.parametrize("choice", ["approve", "deny", "cancel"])
async def test_missed_action_asks_once_before_dispatch(db, choice):
    from test_agent_loop import LoopKit
    from test_authz_approvals import _make_approvals

    from aether.origin import owner_message

    kit = LoopKit(None)
    kit.loop._approvals = await _make_approvals(db)
    kit.loop._config.memory.default_timezone = "Asia/Kolkata"
    kit.add_tool("note_entity", result="saved")
    first = _make_scheduler(db)
    due = datetime(2026, 1, 9, 12, 30, tzinfo=UTC)
    job = await first.create(
        label="Record invoice",
        run_at=due,
        payload={
            "type": "tool",
            "tool": "note_entity",
            "params": {"note": "invoice"},
            "target_revision": kit.tools.resolve("note_entity").spec.definition_digest,
        },
    )
    for _ in range(2):
        restarted = Scheduler(db, first._cipher, AuditLog(db))
        await restarted.overdue_pending()
        await process_due(restarted, kit.loop.execute_scheduled)
    assert not kit.executed
    [(approval_id, question)] = kit.connector.approvals_presented
    assert "missed" in question.lower() and "2026-01-09 18:00 IST" in question
    assert "Record invoice" in question and "once now" in question
    card = await kit.loop._approvals.get(approval_id)
    assert card.review["fields"]["schedule_review"] in question
    assert card.review["fields"]["schedule_review"] in card.preview
    assert (await first.get(job.id)).status == "waiting"
    if choice == "cancel":
        await restarted.cancel(job.ref, owner_message())
        assert not await kit.loop.decide(approval_id, "approve")
    else:
        await kit.loop.decide(approval_id, choice)
    await kit.loop.execute_decision(approval_id, "approved")
    assert len(kit.executed) == int(choice == "approve")
    assert (await first.get(job.id)).status == {
        "approve": "done",
        "deny": "denied",
        "cancel": "cancelled",
    }[choice]


@pytest.mark.integration
async def test_future_legacy_job_waits_for_due_then_fresh_approval(db):
    from test_agent_loop import LoopKit
    from test_authz_approvals import _make_approvals

    kit = LoopKit(None)
    kit.loop._approvals = await _make_approvals(db)
    kit.add_tool("note_entity")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    scheduler = Scheduler(db, Cipher.from_b64(generate_key_b64()), AuditLog(db), clock=lambda: now)
    job = await scheduler.create(
        label="Old job",
        run_at=now + timedelta(hours=1),
        payload={
            "type": "tool",
            "tool": "note_entity",
            "params": {"note": "invoice"},
            "grant": "old",
        },
    )
    await scheduler.overdue_pending()
    await process_due(scheduler, kit.loop.execute_scheduled)
    assert not kit.executed and not kit.connector.approvals_presented
    now = job.run_at
    await process_due(scheduler, kit.loop.execute_scheduled)
    [(approval_id, question)] = kit.connector.approvals_presented
    assert "older" in question.lower() and "missed" not in question.lower()
    assert not kit.executed
    await kit.loop.decide(approval_id, "approve")
    assert kit.executed == [("note_entity", {"note": "invoice"})]
