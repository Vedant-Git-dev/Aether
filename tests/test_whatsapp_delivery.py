"""Exercise the encrypted delivery ledger against a synthetic link and a manual clock."""

import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from test_whatsapp_owner import chat as chat
from test_whatsapp_send import call, owner, policy
from test_whatsapp_send import sender as sender
from test_whatsapp_sync import ACCOUNT, CHAT, message
from test_whatsapp_sync import link as link

from aether.connectors.whatsapp.delivery import DeliveryWorker
from aether.connectors.whatsapp.protocol import Delivery, Receipt
from aether.media.store import MediaStoreFull
from aether.origin import scheduled, use_origin
from aether.scheduler.jobs import Scheduler

pytestmark = pytest.mark.integration


@pytest.fixture
async def queue(sender, monkeypatch):
    wa, b, loop = sender
    wa.config.messaging.whatsapp.pacing = True
    b.now = datetime.now(UTC)
    b.presence = []
    b.evidence = "ambiguous"
    exchange = b.exchange

    async def capture(frame):
        q = frame.payload
        if not isinstance(q, Delivery):
            return await exchange(frame)
        if q.kind == "typing":
            b.presence.append((q.chat, q.active))
        return frame.model_copy(
            update={
                "payload": Receipt(
                    operation=q.operation, message_id=q.operation, outcome=b.evidence
                )
            }
        )

    monkeypatch.setattr(b, "exchange", capture)
    worker = DeliveryWorker(wa, loop, clock=lambda: b.now, draw=Mock(return_value=30))
    wa.delivery = worker
    monkeypatch.setattr(worker, "start", Mock())
    return wa, b, loop, worker


@pytest.mark.parametrize(
    ("wait", "length", "read", "typing"), [(0, 24, 2, 2), (30, 1, 1, 1), (300, 300, 8, 12)]
)
async def test_limits_restart_and_one_submission(queue, db, wait, length, read, typing):
    wa, b, loop, worker = queue
    worker.draw.return_value = wait
    for index in range(3):
        await wa.sync.receive(wa.access, message(str(index), origin="live", body="x" * length))
    with nullcontext() if wait else owner():
        ref = (await loop._execute(call(text="a" * length))).pending_ref
    assert not b.presence and not b.submitted and not worker.draw.called
    await loop.decide(ref, "approve")
    await loop.execute_decision(ref, "approved")
    if wait:
        worker.draw.assert_called_once_with(30, 300)
    else:
        worker.draw.assert_not_called()
        assert not any("queued" in q.text for q in b.sent)
    row, binding = await worker.ledger.next_delivery()
    assert row["status"] == "queued" and row["dispatched_at"] is None
    assert CHAT.encode() not in row["binding_enc"]
    assert (await worker.ledger.get(ref)).status == "approved"
    b.now += timedelta(seconds=wait / 2)
    await wa.stop()
    await wa.resume_link()
    await loop.recover_writes()
    assert await worker.step() == wait / 2 + read
    assert not b.submitted and not b.presence
    await wa.send_to_user("Private test reply")
    assert b.sent[-1].text == "Private test reply"
    b.now += timedelta(seconds=wait / 2 + read)
    await worker.step()
    assert b.presence == [(CHAT, True)] and not b.submitted
    assert await worker.step() == typing
    b.now += timedelta(seconds=typing)
    other = DeliveryWorker(wa, loop, clock=worker.clock)
    await asyncio.gather(worker.step(), other.step())
    assert len(b.submitted) == 1
    assert not any("accepted the message" in q.text for q in b.sent)
    assert b.submitted[0].operation == binding["delivery"]["operation"]
    assert b.presence == [(CHAT, True), (CHAT, False)]
    assert (await worker.ledger.get(ref)).status == "executed"
    assert await worker.step() is None
    assert (
        await db.fetchval(
            "SELECT count(*) FROM audit_log WHERE outcome='WhatsApp message accepted'"
        )
        == 1
    )
    assert (await loop._audit.verify_chain()).ok


@pytest.mark.parametrize(
    "change", ["manual", "incoming", "scope", "disable", "unlink", "policy", "expiry"]
)
async def test_cancel_during_typing(queue, change, db):
    wa, b, loop, worker = queue
    await wa.sync.receive(wa.access, message())
    loop._policy = policy("allow")
    with owner():
        queued = await loop._execute(call())
        assert queued.status == "pending" and "queued" in queued.content
        assert (await loop._execute(call())).status == "pending"
    assert await db.fetchval("SELECT count(*) FROM write_operations") == 1
    worker.draw.assert_not_called()
    await worker.step()
    assert b.presence == [(CHAT, True)]
    if change == "manual":
        await wa.sync.receive(
            wa.access,
            message(
                "answer", origin="live", direction="outgoing", device="primary", author=ACCOUNT
            ),
        )
    elif change == "incoming":
        await wa.sync.receive(wa.access, message("new", origin="live"))
    elif change == "scope":
        await wa.refresh_scope()
    elif change == "disable":
        wa.config.messaging.whatsapp.enabled = False
    elif change == "unlink":
        await wa.disconnect()
    elif change == "policy":
        loop._policy = policy("deny")
    elif change == "expiry":
        b.now += timedelta(days=2)
    b.now += timedelta(seconds=2)
    await worker.step()
    assert not b.submitted
    assert await db.fetchval("SELECT status FROM write_operations") == "refused"
    expected = "WhatsApp message expired" if change == "expiry" else "WhatsApp message canceled"
    assert expected in [entry["outcome"] for entry in await loop._audit.recent()]
    if change in {"manual", "incoming", "policy", "expiry"}:
        assert b.presence[-1] == (CHAT, False)


@pytest.mark.parametrize("review", [True, False])
async def test_file_only_pin_and_unrelated_arrival(queue, db, review):
    wa, b, loop, worker = queue
    wa.config.media.storage_quota_mb = 1
    await wa.sync.receive(wa.access, message())
    content = b"x" * 1048576
    media = await wa.sync.media.put(content, filename="file.txt")
    if not review:
        loop._policy = policy("allow")
    with owner():
        pending = await loop._execute(call(text="", media_id=media.media_id))
    if review:
        await loop.decide(pending.pending_ref, "approve")
    with pytest.raises(MediaStoreFull):
        await wa.sync.media.put(b"new")
    await wa.sync.receive(
        wa.access, message("group", origin="live", chat_type="group", chat="111@g.us")
    )
    b.now += timedelta(seconds=30)
    await worker.step()
    assert not b.presence and len(b.submitted) == 1
    assert b.files[b.submitted[0].operation] == content
    await wa.sync.media.put(b"new")
    assert await db.fetchval("SELECT media_id FROM write_operations") is None


@pytest.mark.parametrize("crash", ["enqueue", "marker", "receipt"])
async def test_crash_and_reconciliation(queue, monkeypatch, db, crash):
    wa, b, loop, worker = queue
    with owner():
        ref = (await loop._execute(call())).pending_ref

    class Crash(BaseException):
        pass

    async def fail(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        if crash == "enqueue":
            patch.setattr(worker.ledger, "_queue", fail)
            with pytest.raises(Crash):
                await loop.decide(ref, "approve")
            assert await db.fetchval("SELECT status FROM write_operations") == "reserved"
        else:
            await loop.decide(ref, "approve")
            b.now += timedelta(seconds=40)
            if crash == "marker":
                exchange = b.exchange

                async def lost(frame):
                    if frame.payload.kind == "send":
                        raise Crash
                    return await exchange(frame)

                patch.setattr(b, "exchange", lost)
            else:
                patch.setattr(worker.ledger, "finish_delivery", fail)
            with pytest.raises(Crash):
                await worker.step()
            assert await db.fetchval("SELECT status FROM write_operations") == "dispatched"
    await loop.recover_writes()
    b.now += timedelta(seconds=40)
    await worker.step()
    await loop.recover_writes()
    await worker.reconcile()
    if crash == "enqueue":
        assert len(b.submitted) == 1
    else:
        assert (await worker.ledger.get(ref)).status == "uncertain"
        assert not await worker.ledger.next_delivery()
        if crash == "marker":
            assert not b.submitted
            return
        b.evidence = "delivered"
        await worker.reconcile()
        await worker.reconcile()
        assert len(b.submitted) == 1
        assert "confirmed delivery" in b.sent[-1].text
    assert (await worker.ledger.get(ref)).status == "executed"


async def test_schedule_ignores_conversation_delay(queue, db):
    wa, b, loop, worker = queue
    await wa.sync.receive(wa.access, message())
    scheduler = Scheduler(db, wa.store.cipher, loop._audit)
    await scheduler.create(label="Scheduled", run_at=b.now - timedelta(seconds=1), payload={})
    (action,) = await scheduler.claim_due()
    with use_origin(scheduled(action.id)):
        ref = (await loop._execute(call())).pending_ref
    await wa.sync.receive(wa.access, message("new", origin="live"))
    await loop.decide(ref, "approve")
    assert not worker.draw.called and not b.presence and len(b.submitted) == 1
    assert (await scheduler.get(action.id)).status == "done"


async def test_background_worker_and_late_receipt(sender, db, monkeypatch):
    from aether.connectors.whatsapp.protocol import Idle

    wa, b, loop = sender
    cfg = wa.config.messaging.whatsapp
    cfg.pacing = True
    cfg.delay_min_seconds = cfg.delay_max_seconds = 0
    exchange = b.exchange
    b.status = "ambiguous"

    async def capture(frame):
        q = frame.payload
        if q.kind == "typing":
            raise OSError
        if q.kind == "reconcile":
            return frame.model_copy(
                update={
                    "payload": Receipt(
                        operation=q.operation, message_id=q.operation, outcome="read"
                    )
                }
            )
        return await exchange(frame)

    monkeypatch.setattr(b, "exchange", capture)
    with owner():
        ref = (await loop._execute(call())).pending_ref
    await loop.decide(ref, "approve")
    async with asyncio.timeout(5):
        while (await loop._approvals.get(ref)).status != "uncertain":
            await asyncio.sleep(0.01)
        b.inbox.append(Idle(receipts=True))
        while (await loop._approvals.get(ref)).status != "executed":
            await asyncio.sleep(0.01)
    assert len(b.submitted) == 1
    assert await wa.store.established(wa.identity.link_id, CHAT)
    assert sum(row["outcome"] == "WhatsApp message read" for row in await loop._audit.recent()) == 1


@pytest.mark.parametrize("state", ["discard", "normal", "crash"])
async def test_task_link(queue, db, state, monkeypatch):
    from aether.origin import OriginKind, TurnOrigin
    from aether.proactive.store import ProactiveStore

    wa, b, loop, worker = queue
    await wa.sync.receive(wa.access, message())
    tasks = ProactiveStore(db, wa.store.cipher, loop._audit)
    task = await tasks.claim(
        skill="followups", key="thread", label="draft", opportunity={}, day="2026-10-17"
    )
    with use_origin(TurnOrigin(OriginKind.UNPROMPTED, {"task_id": task.id})):
        ref = (await loop._execute(call())).pending_ref
    await tasks.finish(task.id, "draft", status="waiting")
    await tasks.link_approval(task.id, ref)
    await loop.decide(ref, "approve")
    assert (await tasks.get(task.id)).status == "waiting"
    discard = state == "discard"
    if discard:
        await tasks.record_feedback(task.id, "discarded")
    b.now += timedelta(seconds=40)
    if state == "crash":
        with monkeypatch.context() as patch:
            patch.setattr(
                worker.ledger, "finish_delivery", Mock(side_effect=asyncio.CancelledError)
            )
            with pytest.raises(asyncio.CancelledError):
                await worker.step()
        await loop.recover_writes()
        assert (await tasks.get(task.id)).status == "uncertain"
        b.evidence = "delivered"
        await worker.reconcile()
    else:
        await worker.step()
    assert len(b.submitted) == int(not discard)
    assert (await tasks.get(task.id)).status == ("failed" if discard else "done")


async def test_replay_does_not_cancel_and_changed_draft_needs_review(queue):
    wa, b, loop, worker = queue
    for key in ("start", "next"):
        await wa.sync.receive(wa.access, message(key, origin="live"))
    events = await wa.sync.events.list_since(0)
    assert sum(not e.meta.get("coalesced") for e in events) == 1
    with owner():
        ref = (await loop._execute(call())).pending_ref
    await wa.sync.receive(wa.access, message("new", origin="live"))
    await loop.decide(ref, "approve")
    assert not worker.draw.called and not await worker.ledger.next_delivery()
    with owner("again"):
        ref = (await loop._execute(call(text="Updated"))).pending_ref
    await loop.decide(ref, "approve")
    await wa.sync.receive(wa.access, message("new", origin="live"))
    b.now += timedelta(seconds=40)
    await worker.step()
    assert [q.text for q in b.submitted] == ["Updated"]


async def test_unreadable_timer_does_not_block_other_work(queue, db):
    wa, b, loop, worker = queue
    await wa.sync.receive(wa.access, message())
    loop._policy = policy("allow")
    with owner():
        await loop._execute(call())
    await db.execute("UPDATE write_operations SET binding_enc='broken'")
    with owner("other"):
        await loop._execute(call(text="Separate request"))
    b.now += timedelta(seconds=40)
    await worker.step()
    await worker.step()
    assert [q.text for q in b.submitted] == ["Separate request"]
    assert not await worker.ledger.next_delivery()
