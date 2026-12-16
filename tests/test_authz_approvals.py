"""Approvals store tests — all behind the integration marker (real Postgres
and real encryption round-trips; no unit-testable logic lives here)."""

from __future__ import annotations

import pytest

from aether.authz.approvals import APPROVED, DENIED, FAILED, PENDING, Approvals
from aether.authz.audit import AuditLog
from aether.memory.crypto import Cipher, CryptoError, generate_key_b64


async def _make_approvals(db, ttl_hours: float = 24.0) -> Approvals:
    cipher = Cipher.from_b64(generate_key_b64())
    return Approvals(db, cipher, AuditLog(db), ttl_hours=ttl_hours)


@pytest.mark.integration
async def test_create_parks_the_call_encrypted(db) -> None:
    approvals = await _make_approvals(db)
    approval = await approvals.create(
        tool_name="telegram__send_message",
        params={"chat_id": 123, "text": "happy birthday!"},
        rules_matched="builtin:risky",
        note="reaches an external system or is hard to undo",
    )
    assert approval.status == PENDING
    assert approval.params == {"chat_id": 123, "text": "happy birthday!"}

    # what's on disk is ciphertext, not the params
    raw = await db.fetchval("SELECT params_enc FROM pending_approvals WHERE id = $1", approval.id)
    assert b"happy birthday" not in raw

    # and it comes back through the normal read path — why-it's-parked included
    fetched = await approvals.get(approval.id)
    assert fetched is not None
    assert fetched.params == {"chat_id": 123, "text": "happy birthday!"}
    assert fetched.rules_matched == "builtin:risky"
    assert fetched.note == "reaches an external system or is hard to undo"

    pending = await approvals.list_pending()
    assert [(p.rules_matched, p.note) for p in pending] == [
        ("builtin:risky", "reaches an external system or is hard to undo")
    ]


@pytest.mark.integration
async def test_ciphertext_is_bound_to_its_row(db) -> None:
    approvals = await _make_approvals(db)
    a = await approvals.create(tool_name="t__one", params={"secret": "one"})
    b = await approvals.create(tool_name="t__two", params={"secret": "two"})

    blob_a = await db.fetchval("SELECT params_enc FROM pending_approvals WHERE id = $1", a.id)
    with pytest.raises(CryptoError):
        # AAD includes the record id — swapping blobs between rows fails
        approvals._cipher.decrypt_text(blob_a, aad=f"pending_approvals:params_enc:{b.id}")


@pytest.mark.integration
async def test_approve_and_deny_decide_pending_rows(db) -> None:
    approvals = await _make_approvals(db)
    parked = await approvals.create(tool_name="mail__send_email", params={"to": "a@b.c"})
    denied = await approvals.create(tool_name="payments__pay", params={"amount": 5})

    approved = await approvals.decide(parked.id, APPROVED)
    assert approved is not None
    assert approved.status == APPROVED
    assert approved.decided_by == "user"
    assert approved.decided_at is not None
    assert approved.params == {"to": "a@b.c"}

    refused = await approvals.decide(denied.id, DENIED, decided_by="user")
    assert refused is not None
    assert refused.status == DENIED

    # already decided — deciding again changes nothing
    assert await approvals.decide(parked.id, DENIED) is None


@pytest.mark.integration
async def test_invalid_decision_value_rejected(db) -> None:
    approvals = await _make_approvals(db)
    with pytest.raises(ValueError, match="must be"):
        await approvals.decide(1, "maybe")


@pytest.mark.integration
async def test_list_pending_returns_only_pending(db) -> None:
    approvals = await _make_approvals(db)
    keep = await approvals.create(tool_name="t__keep", params={"a": 1})
    await approvals.create(tool_name="t__gone", params={"a": 2})
    await approvals.decide(keep.id + 1, DENIED)  # the second row

    pending = await approvals.list_pending()
    assert [p.id for p in pending] == [keep.id]
    assert pending[0].tool_name == "t__keep"


@pytest.mark.integration
async def test_find_pending_matches_the_exact_call_once(db) -> None:
    # the park path's once-per-request guard: the same tool and params find
    # their waiting row; a decided row, an expired one, and a different
    # params run all miss
    approvals = await _make_approvals(db)
    stale = await approvals.create(tool_name="t__mail", params={"to": "a@b.c"})
    await approvals.create(tool_name="t__mail", params={"to": "x@y.z"})
    decided = await approvals.create(tool_name="t__mail", params={"to": "q@r.s"})
    await approvals.decide(decided.id, APPROVED)
    await db.execute(
        "UPDATE pending_approvals SET expires_at = now() - interval '1 hour' WHERE id = $1",
        stale.id,
    )

    hit = await approvals.find_pending("t__mail", {"to": "x@y.z"})
    assert hit is not None and hit.tool_name == "t__mail"
    assert await approvals.find_pending("t__mail", {"to": "a@b.c"}) is None  # expired
    assert await approvals.find_pending("t__mail", {"to": "q@r.s"}) is None  # decided
    assert await approvals.find_pending("t__other", {"to": "x@y.z"}) is None  # other tool


@pytest.mark.integration
async def test_expire_overdue_flips_and_audits(db) -> None:
    approvals = await _make_approvals(db, ttl_hours=0.0)  # expires immediately
    stale = await approvals.create(tool_name="t__stale", params={"x": 1})

    expired = await approvals.expire_overdue()
    assert expired == 1
    assert (await approvals.get(stale.id)).status == "expired"

    # an expired approval can no longer be decided
    assert await approvals.decide(stale.id, APPROVED) is None

    # the expiry landed in the audit chain
    audit_rows = await db.fetch("SELECT * FROM audit_log WHERE outcome = 'approval expired'")
    assert len(audit_rows) == 1


@pytest.mark.integration
async def test_mark_executed_flips_approved_rows_only(db) -> None:
    approvals = await _make_approvals(db)
    parked = await approvals.create(tool_name="t__x", params={"x": 1})
    fresh = await approvals.create(tool_name="t__y", params={"y": 2})

    # not approved yet — no-op
    await approvals.mark_executed(parked.id)
    assert (await approvals.get(parked.id)).status == PENDING

    await approvals.decide(fresh.id, APPROVED)
    await approvals.mark_executed(fresh.id)
    assert (await approvals.get(fresh.id)).status == "executed"


@pytest.mark.integration
async def test_mark_failed_flips_approved_rows_only(db) -> None:
    approvals = await _make_approvals(db)
    parked = await approvals.create(tool_name="t__x", params={"x": 1})
    doomed = await approvals.create(tool_name="t__y", params={"y": 2})

    # not approved yet — no-op
    await approvals.mark_failed(parked.id)
    assert (await approvals.get(parked.id)).status == PENDING

    await approvals.decide(doomed.id, APPROVED)
    await approvals.mark_failed(doomed.id)
    assert (await approvals.get(doomed.id)).status == FAILED

    # a failed approval is closed for good: no re-decide, no execute
    assert await approvals.decide(doomed.id, DENIED) is None
    await approvals.mark_executed(doomed.id)
    assert (await approvals.get(doomed.id)).status == FAILED

    # the failure landed in the audit chain
    rows = await db.fetch(
        "SELECT outcome FROM audit_log WHERE outcome = 'could not run after approval'"
    )
    assert len(rows) == 1


@pytest.mark.integration
async def test_fail_pending_matching_closes_only_that_apps_holds(db) -> None:
    approvals = await _make_approvals(db)
    gmail = await approvals.create(tool_name="gmail__send_email", params={"to": "a@b.c"})
    calendar = await approvals.create(tool_name="calendar__create_event", params={"title": "x"})

    failed = await approvals.fail_pending_matching(
        "gmail__", "gmail was disconnected — the held action did not run"
    )

    assert failed == 1
    assert (await approvals.get(gmail.id)).status == FAILED
    assert (await approvals.get(calendar.id)).status == PENDING
    rows = await db.fetch(
        "SELECT tool_name, outcome FROM audit_log"
        " WHERE outcome = 'gmail was disconnected — the held action did not run'"
    )
    assert [(r["tool_name"], r["outcome"]) for r in rows] == [
        ("gmail__send_email", "gmail was disconnected — the held action did not run")
    ]


@pytest.mark.integration
async def test_every_step_is_audited(db) -> None:
    approvals = await _make_approvals(db)
    parked = await approvals.create(
        tool_name="mail__send_email", params={"to": "a@b.c"}, rules_matched="builtin:risky"
    )
    await approvals.decide(parked.id, APPROVED)
    await approvals.mark_executed(parked.id)

    rows = await db.fetch("SELECT decision, outcome FROM audit_log ORDER BY seq")
    assert [r["decision"] for r in rows] == ["approve", "allow", "info"]
    assert [r["outcome"] for r in rows] == [
        "parked for approval",
        "approved by user",
        "executed after approval",
    ]

    # the chain across all those appends still verifies
    verification = await AuditLog(db).verify_chain()
    assert verification.ok is True
    assert verification.entries == 3


@pytest.mark.integration
async def test_create_marks_the_row_with_its_media_id(db) -> None:
    """A media-carrying park writes the indexed reference — the column the
    eviction-time protected-set query reads. None stays None: a plain park
    never writes a bogus reference."""
    approvals = await _make_approvals(db)
    with_media = await approvals.create(
        tool_name="mail__send_message", params={"to": "a@b.c", "media_id": 7}, media_id=7
    )
    without = await approvals.create(tool_name="mail__send_message", params={"to": "x@y.z"})

    assert (
        await db.fetchval("SELECT media_id FROM pending_approvals WHERE id = $1", with_media.id)
    ) == 7
    assert (
        await db.fetchval("SELECT media_id FROM pending_approvals WHERE id = $1", without.id)
    ) is None


@pytest.mark.integration
async def test_decide_clears_the_media_reference(db) -> None:
    """Hygiene, not correctness — the eviction query filters by pending
    status regardless — but a decided row must not carry a stale reference."""
    approvals = await _make_approvals(db)
    parked = await approvals.create(
        tool_name="mail__send_message", params={"to": "a@b.c", "media_id": 7}, media_id=7
    )

    await approvals.decide(parked.id, APPROVED)

    assert (
        await db.fetchval("SELECT media_id FROM pending_approvals WHERE id = $1", parked.id)
    ) is None


@pytest.mark.integration
async def test_inbound_restart_claims_only_unprocessed_messages(db):
    import asyncio

    from aether.memory.inbound import DbInboundStates

    cipher = Cipher.from_b64(generate_key_b64())
    ledger = DbInboundStates(db, cipher)
    original = await ledger.record("telegram", "1", "7")
    assert await ledger.record("telegram", "2", "7")
    restarted = DbInboundStates(db, cipher)
    claims = await asyncio.gather(*(restarted.claim("telegram", "1", "7") for _ in range(2)))
    assert [row.id for row in claims if row] == [original.id]
    assert not await ledger.claim("telegram", "1", "7")
    await restarted.mark_answered(original.id)
    assert not await ledger.claim("telegram", "1", "7")


@pytest.mark.integration
async def test_legacy_inbound_blocks_only_its_own_chat(db):
    from aether.memory.inbound import DbInboundStates

    ledger = DbInboundStates(db, Cipher.from_b64(generate_key_b64()))
    legacy = await ledger.record("telegram", "1", "7", key="telegram:7")
    await ledger.mark_answered(legacy.id)
    assert not await ledger.claim("telegram", "1", "7")
    assert await ledger.claim("telegram", "2", "7")
    assert (await ledger.get(legacy.id)).terminal


@pytest.mark.integration
async def test_definition_binding_round_trip_with_legacy_row(db):
    approvals = await _make_approvals(db)
    legacy = await approvals.create(tool_name="app__act", params={"id": 1})
    bound = await approvals.create(
        tool_name="app__act", params={"id": 1}, definition_digest="reviewed"
    )
    assert (await approvals.get(legacy.id)).definition_digest == ""
    assert (await approvals.find_pending("app__act", {"id": 1}, "reviewed")).id == bound.id
    decided = await approvals.decide(bound.id, APPROVED)
    assert decided.definition_digest == "reviewed"
    assert decided.params == {"id": 1}
