"""Two independent workers, real transactions and fake effects only."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_authz_approvals import _review_kit

from aether.authz.approvals import APPROVED, Approvals
from aether.authz.audit import AuditLog
from aether.authz.policy import Policy
from aether.config import AuthzRule
from aether.llm.types import ToolCall
from aether.memory.crypto import Cipher, generate_key_b64
from aether.memory.seal_migrate import retokenize
from aether.origin import owner_message, use_origin

pytestmark = pytest.mark.integration


def send(name="gmail__send_email", plain="Send it"):
    return ToolCall(
        plain,
        name,
        {"to": "sam@example.invalid", "subject": "Hello", "body": "Test", "_plain": plain},
    )


async def worker(db, cipher, *, allow=False):
    kit, _, _, writes = await _review_kit(db)
    loop = kit.loop
    loop._audit = AuditLog(db)
    loop._approvals = Approvals(db, cipher, loop._audit)
    if allow:
        loop._policy = Policy([AuthzRule(tool_pattern="gmail__send_email", decision="allow")])
    return kit, writes


@pytest.mark.parametrize("allow", [False, True])
async def test_competing_aliases_and_new_owner_request(db, allow):
    cipher = Cipher.from_b64(generate_key_b64())
    a, first = await worker(db, cipher, allow=allow)
    b, second = await worker(db, cipher, allow=allow)
    alias = a.tools.get("gmail__send_email").spec.id
    barrier = asyncio.Barrier(2)

    async def propose(kit, call):
        await barrier.wait()
        return await kit.loop._execute(call)

    with use_origin(owner_message({"message_ids": ["one"]})):
        x, y = await asyncio.gather(propose(a, send()), propose(b, send(alias, "Mail Sam")))
        if not allow:
            assert x.pending_ref == y.pending_ref and x.pending_ref
            assert len(await a.loop._approvals.list_pending()) == 1
            assert len(a.connector.approvals_presented + b.connector.approvals_presented) == 1
            await a.loop._approvals.decide(x.pending_ref, APPROVED)
            await asyncio.gather(
                *(k.loop.execute_decision(x.pending_ref, APPROVED) for k in (a, b))
            )
        assert len(first + second) == 1
        replay = await b.loop._execute(send(alias, "Repeat"))
        assert replay.status == "ok" and replay.outcome.receipt["ref"] == "meeting"
        assert len(first + second) == 1
    with use_origin(owner_message({"message_ids": ["two"]})):
        fresh = await a.loop._execute(send())
        if not allow:
            assert fresh.pending_ref != x.pending_ref
            await a.loop.decide(fresh.pending_ref, "approve")
    assert len(first + second) == 2
    assert (await a.loop._audit.verify_chain()).ok


@pytest.mark.parametrize("interrupt", ["before_claim", "marker", "sent", "audit", "ack"])
async def test_dispatch_interruption(db, monkeypatch, interrupt):
    cipher = Cipher.from_b64(generate_key_b64())
    kit, writes = await worker(db, cipher)
    loop = kit.loop
    ref = (await loop._execute(send())).pending_ref
    await loop._approvals.decide(ref, APPROVED)
    execute = kit.tools.execute_outcome

    async def stop(*args, **kwargs):
        if interrupt == "sent":
            await execute(*args, **kwargs)
        raise asyncio.CancelledError

    if interrupt != "before_claim":
        if interrupt == "audit":
            monkeypatch.setattr(loop._audit, "append", stop)
        elif interrupt == "ack":
            monkeypatch.setattr(loop, "_acknowledge_decision", stop)
        else:
            monkeypatch.setattr(kit.tools, "execute_outcome", stop)
        with pytest.raises(asyncio.CancelledError):
            await loop.execute_decision(ref, APPROVED)
    other, later = await worker(db, cipher)
    await other.loop.recover_writes()
    await other.loop.recover_writes()
    result = await other.loop._execute(send())
    assert len(writes + later) == (0 if interrupt == "marker" else 1)
    if interrupt in ("marker", "sent"):
        assert result.status == "uncertain" and other.connector.sent
        assert (await other.loop._approvals.get(ref)).status == "uncertain"
    else:
        assert result.status == "ok" and result.outcome.receipt["ref"] == "meeting"
        assert (await other.loop._approvals.get(ref)).status == "executed"
    assert not await other.loop._approvals.list_pending()


async def test_rotation_blocks_claims_until_tokens_rebuilt(db):
    original = generate_key_b64()
    old = Cipher.from_b64(original)
    new = Cipher.from_b64(
        generate_key_b64(), key_id="next", previous_id="k1", previous_b64=original
    )
    kit, writes = await worker(db, old, allow=True)
    assert (await kit.loop._execute(send())).status == "ok"
    other, later = await worker(db, new, allow=True)
    assert (await other.loop._execute(send())).status == "unavailable"
    assert not later
    [result] = await retokenize(db, new, tables={"write_operations"})
    assert result.updated == 1 and not result.failed
    assert (await other.loop._execute(send())).outcome.receipt["ref"] == "meeting"
    assert (await kit.loop._execute(send())).status == "unavailable"
    assert len(writes + later) == 1


async def test_allowed_crash_after_send_and_expiry(db, monkeypatch):
    cipher = Cipher.from_b64(generate_key_b64())
    kit, writes = await worker(db, cipher, allow=True)
    execute = kit.tools.execute_outcome

    async def stop(*args):
        await execute(*args)
        raise asyncio.CancelledError

    monkeypatch.setattr(kit.tools, "execute_outcome", stop)
    with pytest.raises(asyncio.CancelledError):
        await kit.loop._execute(send())
    other, later = await worker(db, cipher, allow=True)
    await other.loop.recover_writes()
    assert (await other.loop._execute(send())).status == "uncertain"
    assert other.connector.sent
    assert "Check the destination" in await other.loop._status_command()
    with use_origin(owner_message({"message_ids": ["another"]})):
        assert (await other.loop._execute(send())).status == "uncertain"
    await db.execute("UPDATE write_operations SET expires_at=now()")
    await other.loop._approvals.expire_overdue()
    await other.loop.recover_writes()
    assert not await db.fetchval("SELECT count(*) FROM write_operations")
    assert len(writes + later) == 1


async def test_partial_document_survives_interruption(db, monkeypatch):
    from aether.providers.runtime import ProviderContext

    cipher = Cipher.from_b64(generate_key_b64())
    kit, writes = await worker(db, cipher)
    post = AsyncMock(side_effect=[{"documentId": "private-doc"}, asyncio.CancelledError()])
    monkeypatch.setattr(ProviderContext, "json", post)
    call = ToolCall("d", "docs__create_document", {"title": "Minutes", "text": "Details"})
    held = await kit.loop._execute(call)
    with pytest.raises(asyncio.CancelledError):
        await kit.loop.decide(held.pending_ref, "approve")
    await kit.loop.recover_writes()
    prior = await kit.loop._execute(call)
    assert prior.status == "uncertain" and prior.outcome.receipt == {"document_id": "private-doc"}
    assert post.await_count == 2 and not writes
    row = await db.fetchrow("SELECT binding_enc,receipt_enc FROM write_operations")
    assert b"private-doc" not in row["receipt_enc"] and b"Minutes" not in row["binding_enc"]


async def test_incomplete_rotation_pauses_approved_work(db):
    original = generate_key_b64()
    old = Cipher.from_b64(original)
    new = Cipher.from_b64(
        generate_key_b64(), key_id="next", previous_id="k1", previous_b64=original
    )
    kit, first = await worker(db, old)
    for message in ["one", "two"]:
        with use_origin(owner_message({"message_ids": [message]})):
            held = await kit.loop._execute(send())
            await kit.loop._approvals.decide(held.pending_ref, APPROVED)
    original_blob = await db.fetchval(
        "SELECT binding_enc FROM write_operations WHERE approval_id=$1", held.pending_ref
    )
    await db.execute(
        "UPDATE write_operations SET binding_enc=$1 WHERE approval_id=$2",
        b"broken",
        held.pending_ref,
    )
    [result] = await retokenize(db, new, tables={"write_operations"})
    assert result.updated == result.failed == 1
    other, second = await worker(db, new)
    await other.loop.recover_writes()
    await other.loop.execute_decision(held.pending_ref, APPROVED)
    assert not first + second
    await db.execute(
        "UPDATE write_operations SET binding_enc=$1 WHERE approval_id=$2",
        original_blob,
        held.pending_ref,
    )
    [result] = await retokenize(db, new, tables={"write_operations"})
    assert result.updated == 2 and not result.failed
    await other.loop.recover_writes()
    assert len(second) == 2


async def test_stale_or_expired_approval_never_resumes(db):
    cipher = Cipher.from_b64(generate_key_b64())
    kit, writes = await worker(db, cipher)
    ref = (await kit.loop._execute(send())).pending_ref
    await kit.loop._approvals.decide(ref, APPROVED)
    kit.loop._policy = Policy([AuthzRule(tool_pattern="gmail__send_email", decision="deny")])
    await kit.loop.recover_writes()
    assert not writes and (await kit.loop._approvals.get(ref)).status == "failed"
    kit.loop._policy = Policy([])
    with use_origin(owner_message({"message_ids": ["new"]})):
        ref = (await kit.loop._execute(send())).pending_ref
        await kit.loop._approvals.decide(ref, APPROVED)
    await db.execute("UPDATE write_operations SET expires_at=now()")
    await kit.loop.recover_writes()
    await kit.loop.execute_decision(ref, APPROVED)
    assert not writes


async def test_allowed_claim_rechecks_policy_after_wait(db, monkeypatch):
    kit, writes = await worker(db, Cipher.from_b64(generate_key_b64()), allow=True)
    store = kit.loop._approvals
    claim = store.claim_allowed

    async def revoke(binding):
        kit.loop._policy = Policy([AuthzRule(tool_pattern="gmail__send_email", decision="deny")])
        return await claim(binding)

    monkeypatch.setattr(store, "claim_allowed", revoke)
    assert (await kit.loop._execute(send())).is_error
    assert not writes


async def test_remote_call_holds_no_transaction(db, monkeypatch):
    cipher = Cipher.from_b64(generate_key_b64())
    kit, first = await worker(db, cipher, allow=True)
    other, second = await worker(db, cipher, allow=True)
    entered = asyncio.Event()
    release = asyncio.Event()
    execute = kit.tools.execute_outcome

    async def blocked(*args):
        entered.set()
        await release.wait()
        return await execute(*args)

    monkeypatch.setattr(kit.tools, "execute_outcome", blocked)
    async with asyncio.TaskGroup() as group:
        attempt = group.create_task(kit.loop._execute(send()))
        await entered.wait()
        try:
            async with db.acquire() as conn, conn.transaction():
                await conn.execute("LOCK TABLE write_operations IN ACCESS EXCLUSIVE MODE NOWAIT")
                assert await conn.fetchval("SELECT dispatched_at FROM write_operations")
            assert (await other.loop._execute(send())).status == "uncertain"
        finally:
            release.set()
    assert attempt.result().status == "ok" and len(first + second) == 1


async def test_approval_deletion_removes_operation_evidence(db):
    kit, writes = await worker(db, Cipher.from_b64(generate_key_b64()))
    ref = (await kit.loop._execute(send())).pending_ref
    await kit.loop.decide(ref, "approve")
    assert len(writes) == 1
    assert await db.fetchval("SELECT receipt_enc IS NOT NULL FROM write_operations")
    await db.execute("DELETE FROM pending_approvals WHERE id=$1", ref)
    assert not await db.fetchval("SELECT count(*) FROM write_operations")


async def test_allowed_receipt_survives_audit_failure(db, monkeypatch):
    cipher = Cipher.from_b64(generate_key_b64())
    kit, first = await worker(db, cipher, allow=True)
    monkeypatch.setattr(kit.loop._audit, "append", AsyncMock(side_effect=OSError("audit")))
    with pytest.raises(OSError, match="audit"):
        await kit.loop._execute(send())
    other, later = await worker(db, cipher, allow=True)
    await other.loop.recover_writes()
    replay = await other.loop._execute(send())
    assert replay.outcome.receipt["ref"] == "meeting" and len(first + later) == 1
    assert (await other.loop._audit.verify_chain()).ok
    assert await db.fetchval("SELECT count(*) FROM audit_log WHERE decision='allow'") == 1
    assert not await db.fetchval("SELECT count(*) FROM audit_pending")


async def test_rotated_intent_collision_keeps_claims_paused(db):
    old = generate_key_b64()
    new = Cipher.from_b64(generate_key_b64(), key_id="next", previous_id="k1", previous_b64=old)
    kit, first = await worker(db, Cipher.from_b64(old), allow=True)
    await kit.loop._execute(send())
    with use_origin(owner_message({"message_ids": ["two"]})):
        await kit.loop._execute(send())
    rows = await db.fetch("SELECT id,binding_enc FROM write_operations ORDER BY id")
    binding = new.decrypt_json(
        rows[0]["binding_enc"], aad=f"write_operations:binding_enc:{rows[0]['id']}"
    )
    duplicate = new.encrypt_json(binding, aad=f"write_operations:binding_enc:{rows[1]['id']}")
    await db.execute(
        "UPDATE write_operations SET binding_enc=$1 WHERE id=$2", duplicate, rows[1]["id"]
    )
    [result] = await retokenize(db, new, tables={"write_operations"})
    assert result.updated == result.failed == 1
    next_worker, later = await worker(db, new, allow=True)
    assert (await next_worker.loop._execute(send())).status == "unavailable"
    assert len(first) == 2 and not later
