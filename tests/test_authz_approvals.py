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


async def _review_kit(db):
    import httpx
    from test_agent_loop import LoopKit
    from test_provider_runtime import FakeOAuth, FakeStore, _runtime

    from aether.providers.google import CALENDAR_EVENTS, DRIVE_FILE, GMAIL_COMPOSE, GOOGLE_PROVIDER
    from aether.providers.types import ProviderConnection

    writes = []
    target = {"etag": '"one"', "id": "meeting", "summary": "Original"}

    reads = []

    def endpoint(request):
        if request.method == "GET":
            reads.append(request)
            if len(reads) == 3 and "final_raw" in target:
                target["message"]["raw"] = target["final_raw"]
            return httpx.Response(200, json=target)
        writes.append(request)
        if target.get("rate_limit"):
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"id": "meeting", "replies": [{}]})

    account = ProviderConnection(
        "google",
        "oauth",
        account_id="owner@example.invalid",
        scopes=f"{GMAIL_COMPOSE} {CALENDAR_EVENTS} {DRIVE_FILE}",
        access_token="fake",
    )
    kit = LoopKit(None)
    kit.loop._approvals = await _make_approvals(db)
    runtime = _runtime(FakeStore(account), FakeOAuth(), endpoint, definitions=[GOOGLE_PROVIDER])
    runtime._registry = kit.tools
    await runtime.register_tools()
    return kit, account, target, writes


async def _park_mail(kit):
    from aether.llm.types import ToolCall

    args = {
        "to": "to@example.invalid",
        "cc": "cc@example.invalid",
        "bcc": "hidden@example.invalid",
        "subject": "Hello",
        "body": "long message " * 100 + "end",
    }
    result = await kit.loop._execute(ToolCall("m", "gmail__send_email", args))
    assert result.status == "pending"
    return result.pending_ref


@pytest.mark.integration
async def test_review_panel_chat_single_dispatch_and_preview(db):
    import asyncio
    import base64
    import email
    import json

    kit, account, _, writes = await _review_kit(db)
    store = kit.loop._approvals
    ref = await _park_mail(kit)
    card = await store.get(ref)
    barrier = asyncio.Barrier(2)

    async def decide(panel):
        await barrier.wait()
        if panel:
            return await kit.loop.decide(ref, "approve")
        row = await store.decide(ref, APPROVED, decided_by=kit.connector.name)
        if row:
            await asyncio.gather(*(kit.loop.execute_decision(ref, APPROVED) for _ in range(2)))
        return row

    winners = await asyncio.gather(decide(True), decide(False))
    assert sum(bool(item) for item in winners) == 1
    assert len(writes) == 1
    assert (await store.get(ref)).status == "executed"
    assert not await store.list_pending()
    mime = email.message_from_bytes(base64.urlsafe_b64decode(json.loads(writes[0].content)["raw"]))
    assert account.account_id in card.preview
    for key in ("To", "Cc", "Bcc", "Subject"):
        assert mime[key] == card.params[key.lower()] and mime[key] in card.preview
    assert mime.get_payload(decode=True).decode().rstrip("\n") == card.params["body"]
    assert card.params["body"] in card.preview


@pytest.mark.integration
@pytest.mark.parametrize(
    "change",
    [
        "account",
        "grant",
        "unreadable",
        "revoked",
        "key",
        "actor",
        "rule",
        "expiry",
        "to",
        "bcc",
        "body",
        "attachment",
        "legacy",
        "decider",
        "destination",
    ],
)
async def test_review_drift_blocks_dispatch(db, change):
    from aether.authz.policy import Policy
    from aether.config import AuthzRule

    kit, account, _, writes = await _review_kit(db)
    store = kit.loop._approvals
    ref = await _park_mail(kit)
    row = await store.decide(ref, APPROVED)
    if change == "account":
        account.account_id = "other"
    elif change == "unreadable":
        store._cipher = Cipher.from_b64(generate_key_b64())
    elif change == "revoked":
        from aether.tools.grants import CapabilityGrants

        kit.tools.grants = CapabilityGrants(lambda _: False)
    elif change == "grant":
        account.scopes += " extra"
    elif change == "key":
        account.key_id = "other"
    elif change == "actor":
        kit.loop._config.messaging.telegram.owner_id = 99
    elif change == "destination":
        from fakes import FakeSurfaceConnector

        kit.loop._config.messaging.discord.owner_id = 2
        kit.loop._surfaces.add_connectors([FakeSurfaceConnector("discord")])
    elif change == "rule":
        kit.loop._policy = Policy([AuthzRule(tool_pattern=".*", decision="deny")])
    elif change == "expiry":
        await db.execute("UPDATE pending_approvals SET expires_at=now() WHERE id=$1", ref)
    elif change == "decider":
        await db.execute("UPDATE pending_approvals SET decided_by='other' WHERE id=$1", ref)
    elif change == "legacy":
        blob = store._cipher.encrypt_json(
            [row.definition_digest, row.params], aad=f"pending_approvals:params_enc:{ref}"
        )
        await db.execute("UPDATE pending_approvals SET params_enc=$1 WHERE id=$2", blob, ref)
    else:
        row.params[change] = "other"
        await kit.loop._carry_out(row)
    if change not in ("to", "bcc", "body", "attachment"):
        await kit.loop.execute_decision(ref, APPROVED)
    assert not writes
    assert kit.connector.sent and "review" in kit.connector.sent[-1].lower()
    assert (await store.get(ref)).status == FAILED


@pytest.mark.integration
@pytest.mark.parametrize("changed", [True, False])
async def test_review_event_version(db, changed):
    from aether.llm.types import ToolCall

    kit, _, target, writes = await _review_kit(db)
    held = await kit.loop._execute(
        ToolCall("e", "calendar__update_event", {"event_id": "meeting", "summary": "New"})
    )
    assert held.status == "pending"
    if changed:
        target["etag"] = '"two"'
    await kit.loop.decide(held.pending_ref, "approve")
    if changed:
        assert not writes and "review" in kit.connector.sent[-1].lower()
    else:
        assert len(writes) == 1 and writes[0].headers["If-Match"] == '"one"'


@pytest.mark.integration
@pytest.mark.parametrize(
    "change",
    ["none", "deny", "to", "bcc", "body", "attachment", "version", "last_check", "rate_limit"],
)
async def test_review_original_gmail_draft(db, change):
    import base64
    import json
    from email.message import EmailMessage

    from aether.llm.types import ToolCall

    kit, _, target, writes = await _review_kit(db)

    def raw(edit):
        mail = EmailMessage()
        mail["From"] = "me@example.invalid"
        mail["To"] = "other@example.invalid" if edit == "to" else "sam@example.invalid"
        mail["Bcc"] = "other@example.invalid" if edit == "bcc" else "hidden@example.invalid"
        mail["Subject"] = "Report"
        mail.set_content("Changed" if edit == "body" else "Ready")
        mail.add_attachment(
            b"new" if edit == "attachment" else b"old",
            maintype="application",
            subtype="pdf",
            filename="report.pdf",
        )
        mail.set_boundary("same")
        return base64.urlsafe_b64encode(mail.as_bytes()).decode()

    target.update(id="draft", message={"id": "original", "raw": raw("")})
    result = await kit.loop._execute(ToolCall("d", "gmail__send_draft", {"draft_id": "draft"}))
    assert result.status == "pending"
    ref = result.pending_ref
    card = await kit.loop._approvals.get(ref)
    for value in (
        "me@example.invalid",
        "sam@example.invalid",
        "hidden@example.invalid",
        "Report",
        "Ready",
        "report.pdf",
    ):
        assert value in card.preview
    assert not writes
    if change == "version":
        target["message"]["id"] = "changed"
    elif change == "last_check":
        target["final_raw"] = raw("body")
    elif change == "rate_limit":
        target["rate_limit"] = True
    else:
        target["message"]["raw"] = raw(change)
    await kit.loop.decide(ref, "deny" if change == "deny" else "approve")
    if change in ("none", "rate_limit"):
        assert len(writes) == 1
        assert writes[0].url.path.endswith("/drafts/send")
        assert json.loads(writes[0].content) == {"id": "draft"}
    else:
        assert not writes
        if change != "deny":
            assert "review" in kit.connector.sent[-1].lower()


@pytest.mark.integration
async def test_review_withdrawn_task(db):
    from aether.origin import OriginKind, TurnOrigin, use_origin
    from aether.proactive.store import ProactiveStore

    kit, _, _, writes = await _review_kit(db)
    approvals = kit.loop._approvals
    tasks = ProactiveStore(db, approvals._cipher, AuditLog(db))
    task = await tasks.claim(skill="mail", key="m", label="mail", opportunity={}, day="2026-12-15")
    with use_origin(TurnOrigin(OriginKind.UNPROMPTED, {"task_id": task.id})):
        ref = await _park_mail(kit)
    await tasks.finish(task.id, "waiting", status="waiting")
    await tasks.link_approval(task.id, ref)
    await approvals.decide(ref, APPROVED)
    await tasks.record_feedback(task.id, "discarded")
    await tasks.record_feedback(task.id, "approved")
    await kit.loop.execute_decision(ref, APPROVED)
    assert not writes and "review" in kit.connector.sent[-1].lower()


@pytest.mark.integration
async def test_panel_review_legacy_and_current(db):
    from test_api_routes import _app, _client

    kit, account, _, writes = await _review_kit(db)
    approvals = kit.loop._approvals
    legacy = await approvals.create(
        tool_name="gmail__send_email", params={"to": "sam@example.invalid"}
    )
    ref = await _park_mail(kit)
    async with _client(_app(None, approvals=approvals, agent=kit.loop)) as client:
        auth = {"token": "secret"}
        old, card = (await client.get("/api/approvals", params=auth)).json()["pending"]
        assert (
            old["id"] == legacy.id
            and old["params"] == legacy.params
            and "approve" not in old["actions"]
        )
        assert card["params"]["connected_account"] == account.account_id
        assert card["params"]["bcc"] == "hidden@example.invalid"
        account.scopes = ""
        response = await client.post(
            f"/api/approvals/{ref}/decide",
            params=auth,
            json={"decision": "approve", "reference": card["actions"]["approve"]},
        )
        assert not response.json()["ok"] and "review" in response.json()["reason"]
        assert not writes


@pytest.mark.integration
@pytest.mark.parametrize("changed", [False, True])
async def test_review_document_revision(db, changed):
    import json

    from aether.llm.types import ToolCall

    kit, _, target, writes = await _review_kit(db)
    target.update(documentId="doc", revisionId="first", title="Minutes")
    held = await kit.loop._execute(
        ToolCall("doc", "docs__append_text", {"document_id": "doc", "text": "More"})
    )
    assert held.status == "pending"
    if changed:
        target["revisionId"] = "second"
    await kit.loop.decide(held.pending_ref, "approve")
    if changed:
        assert not writes and "review" in kit.connector.sent[-1].lower()
    else:
        assert len(writes) == 1
        assert json.loads(writes[0].content)["writeControl"] == {"requiredRevisionId": "first"}
