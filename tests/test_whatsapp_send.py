"""Synthetic linked accounts, a capturing bridge and the real approval and write stores."""

import asyncio
import base64
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from test_whatsapp_owner import chat as chat
from test_whatsapp_sync import CHAT, message
from test_whatsapp_sync import link as link

from aether.agent.tools import register_native_tools
from aether.authz.approvals import APPROVED
from aether.authz.policy import Policy
from aether.config import AuthzRule, ContactRule
from aether.connectors.whatsapp.access import group_label
from aether.connectors.whatsapp.protocol import Frame, Receipt, Send, SendFile
from aether.llm.types import ToolCall
from aether.memory.entities import Entity
from aether.origin import owner_message, use_origin
from aether.tools.manifest import audit_native_manifests
from aether.whatsapp_identity import number

pytestmark = pytest.mark.integration
TEL = number(CHAT)


@pytest.fixture
async def sender(chat, monkeypatch):
    wa, b, kit, _ = chat
    wa.config.messaging.whatsapp.pacing = False
    loop = kit.loop
    b.files = {}
    b.submitted = []
    b.status = "accepted"
    exchange = b.exchange

    async def capture(frame):
        q = Frame.decode(frame.encode()).payload
        if isinstance(q, SendFile):
            data = b.files.setdefault(q.operation, bytearray())
            assert q.offset == len(data)
            data.extend(base64.b64decode(q.chunk))
            receipt = Receipt(operation=q.operation, message_id=None, outcome="accepted")
        elif q.kind == "discard_file":
            b.discarded = q.operation
            receipt = Receipt(operation=q.operation, message_id=None, outcome="accepted")
        elif isinstance(q, Send):
            b.submitted.append(q)
            receipt = Receipt(operation=q.operation, message_id=q.operation, outcome=b.status)
        else:
            return await exchange(frame)
        return frame.model_copy(update={"payload": receipt})

    monkeypatch.setattr(b, "exchange", capture)
    b.people = []
    b.entities = AsyncMock()
    b.entities.list_people.return_value = b.people
    register_native_tools(
        registry=kit.tools,
        whatsapp=wa,
        events=kit.events,
        entities=b.entities,
        approvals=loop._approvals,
        scheduler=kit.scheduler,
        surfaces=loop._surfaces,
        capture_box=kit.capture_box,
        media=wa.sync.media,
    )
    await kit.tools.refresh_connections()
    return wa, b, loop


def call(recipient=TEL, text="Synthetic text", name="whatsapp__send", **extra):
    return ToolCall("test", name, {"recipient": recipient, "text": text, **extra})


def owner(key="one"):
    return use_origin(owner_message({"message_ids": [key], "supplied_numbers": [TEL]}))


def policy(decision):
    return Policy([AuthzRule(tool_pattern="^send_whatsapp$", decision=decision)])


async def test_first_send_and_policy(sender):
    wa, b, loop = sender
    tools = loop._tools
    assert not audit_native_manifests(tools.native_names())
    for name in ("whatsapp.send", "whatsapp__send", "send_whatsapp"):
        assert tools.available(name) and not tools.get(name).spec.core
        assert (await tools.execute_outcome(name, call().arguments)).status == "refused"
    loop._policy = policy("allow")
    assert (await loop._execute(call())).status == "refused"
    with use_origin(owner_message({"message_ids": ["other"]})):
        assert (await loop._execute(call())).status == "refused"
    with owner():
        pending = await loop._execute(call())
        assert pending.status == "pending"
        approval = await loop._approvals.get(pending.pending_ref)
        assert all(
            s in approval.preview
            for s in (TEL, number(wa.identity.account), "First message", "Synthetic text")
        )
        assert not b.submitted and not await wa.store.established(wa.identity.link_id, CHAT)
    await loop._approvals.decide(approval.id, APPROVED)
    await asyncio.gather(*(loop.execute_decision(approval.id, APPROVED) for _ in range(2)))
    assert len(b.submitted) == 1 and b.submitted[0].chat == CHAT
    assert await wa.store.established(wa.identity.link_id, CHAT)
    with owner("two"):
        for name in ("whatsapp.send", "send_whatsapp"):
            result = await loop._execute(call(name=name))
            assert result.status == "ok"
    assert len(b.submitted) == 2
    assert (await loop._audit.verify_chain()).ok


async def test_refusals_and_stale_review(sender):
    wa, b, loop = sender
    with owner():
        for extra in (
            {"account": "other"},
            {"approved": True},
            {"path": "/tmp/x"},
            {"media_id": -1},
            {"media_id": True},
            {"media_id": 999},
            {"reply_to": 99},
            {"text": ""},
            {"recipient": "Friends"},
            {"recipient": "2025550102"},
            {"recipient": number(wa.identity.owner)},
        ):
            assert (await loop._execute(call(**extra))).status == "refused"
        loop._policy = policy("deny")
        assert (await loop._execute(call())).status == "refused"
        loop._policy = Policy([])
        ref = (await loop._execute(call())).pending_ref
    loop._policy = policy("deny")
    await loop.decide(ref, "approve")
    assert not b.submitted
    assert not await wa.store.established(wa.identity.link_id, CHAT)
    await wa.stop()
    assert (await loop._execute(call())).status == "unavailable"


@pytest.mark.parametrize("status", ["accepted", "uploaded", "ambiguous"])
async def test_file_and_quote(sender, db, status):
    wa, b, loop = sender
    event = await wa.sync.receive(wa.access, message())
    data = b"%PDF-" + b"a" * 270000
    media = await wa.sync.media.put(data, filename="report.pdf")
    b.status = status
    with owner():
        assert (
            await loop._execute(call(text="a" * 1025, media_id=media.media_id))
        ).status == "refused"
        ref = (
            await loop._execute(call(media_id=media.media_id, reply_to=event.event_id))
        ).pending_ref
    assert not b.files
    approval = await loop._approvals.decide(ref, APPROVED)
    assert all(v in approval.preview for v in ("report.pdf", "Synthetic text", "application/pdf"))
    assert (
        await db.fetchval("SELECT media_id FROM pending_approvals WHERE id=$1", ref)
        == media.media_id
    )
    await loop.execute_decision(ref, APPROVED)
    (q,) = b.submitted
    assert q.reply_id == "one" and q.participant == CHAT and q.text == "Synthetic text"
    assert q.filename == "report.pdf" and b.files[q.operation] == data
    assert (await loop._approvals.get(ref)).status == {
        "accepted": "executed",
        "uploaded": "partial",
        "ambiguous": "uncertain",
    }[status]
    assert await db.fetchval("SELECT media_id FROM pending_approvals WHERE id=$1", ref) is None


async def test_changed_file(sender, monkeypatch):
    wa, b, loop = sender
    file = await wa.sync.media.put(b"abc", filename="example.txt")
    with owner():
        ref = (await loop._execute(call(media_id=file.media_id))).pending_ref
    record = await wa.sync.media.get(file.media_id)
    monkeypatch.setattr(wa.sync.media, "get", AsyncMock(return_value=replace(record, data=b"xyz")))
    await loop.decide(ref, "approve")
    assert not b.files and not b.submitted


@pytest.mark.parametrize("chat", [True], indirect=True)
async def test_personal_and_group(sender):
    wa, b, loop = sender
    await wa.sync.receive(wa.access, message())
    assert (await loop._execute(call())).status == "refused"
    contacts = wa.config.contacts.whatsapp
    contacts.allowlist = [ContactRule(platform="whatsapp", handle=TEL)]
    await wa.refresh_scope()
    await wa.sync.receive(wa.access, message())
    b.people.extend(
        [Entity(i, "Alex", 1, [("whatsapp", num)]) for i, num in enumerate([TEL, "+442025550102"])]
    )
    label = group_label(wa.identity.account, wa.directory.groups[0])
    with owner():
        assert (await loop._execute(call("Alex"))).status == "refused"
        assert (await loop._execute(call(label))).status == "refused"
        b.people.pop()
        ref = (await loop._execute(call("Alex"))).pending_ref
        assert ref
    contacts.allowlist = []
    contacts.mode = "off"
    await wa.refresh_scope()
    await loop.decide(ref, "approve")
    assert not b.submitted
    with owner("group"):
        ref = (await loop._execute(call(label))).pending_ref
    await loop.decide(ref, "approve")
    (q,) = b.submitted
    assert q.chat_type == "group" and q.chat == "111@g.us"


@pytest.mark.parametrize("outcome", ["ambiguous", "refused", "uploaded", "deny", "expired"])
async def test_unconfirmed_first_never_establishes(sender, outcome):
    wa, b, loop = sender
    media = await wa.sync.media.put(b"sample", filename="file.txt")
    if outcome == "expired":
        loop._approvals.set_ttl(-1)
    with owner():
        ref = (await loop._execute(call(media_id=media.media_id))).pending_ref
    b.status = outcome
    await loop.decide(ref, "deny" if outcome == "deny" else "approve")
    assert not await wa.store.established(wa.identity.link_id, CHAT)
    if outcome == "refused":
        assert any("WhatsApp refused" in q.text for q in b.sent)
        assert "WhatsApp message refused" in [r["outcome"] for r in await loop._audit.recent()]
    assert len(b.submitted) == int(outcome not in ("expired", "deny"))
    await loop.execute_decision(ref, APPROVED)
    assert len(b.submitted) == int(outcome not in ("expired", "deny"))


async def test_quota_and_revocation_during_staging(sender, monkeypatch):
    from aether.media.store import MediaStoreFull

    wa, b, loop = sender
    wa.config.media.storage_quota_mb = 1
    media = wa.sync.media
    file = await media.put(b"x" * 1048576, filename="example.txt")
    with owner():
        ref = (await loop._execute(call(text="", media_id=file.media_id))).pending_ref
    with pytest.raises(MediaStoreFull):
        await media.put(b"new")
    await loop._approvals.decide(ref, APPROVED)
    with pytest.raises(MediaStoreFull):
        await media.put(b"new")
    previous = b.exchange

    async def revoke(frame):
        result = await previous(frame)
        if isinstance(frame.payload, SendFile):
            loop._policy = policy("deny")
        return result

    monkeypatch.setattr(b, "exchange", revoke)
    await loop.execute_decision(ref, APPROVED)
    assert b.discarded in b.files and not b.submitted
    await media.put(b"new")
    assert not await media.get(file.media_id)


async def test_quote_and_source_deleted(sender, db):
    from test_whatsapp_sync import file

    wa, b, loop = sender
    event = await wa.sync.receive(wa.access, message(attachments=[file(b.data)]))
    async with asyncio.timeout(5):
        while not (
            mid := await db.fetchval(
                "SELECT media_id FROM whatsapp_messages WHERE event_id=$1", event.event_id
            )
        ):
            await asyncio.sleep(0.01)
    label = group_label(wa.identity.account, wa.directory.groups[0])
    with owner():
        assert (await loop._execute(call(label, reply_to=event.event_id))).status == "refused"
        ref = (await loop._execute(call(label, media_id=mid))).pending_ref
    assert ref
    await wa.sync.delete(event_id=event.event_id)
    await loop.decide(ref, "approve")
    assert not b.submitted and not b.files


async def test_membership_change(sender, monkeypatch):
    wa, b, loop = sender
    label = group_label(wa.identity.account, wa.directory.groups[0])
    with owner():
        ref = (await loop._execute(call(label))).pending_ref
    exchange = b.exchange

    async def leave(frame):
        reply = await exchange(frame)
        if frame.payload.kind == "lookup":
            reply.payload.groups.clear()
        return reply

    monkeypatch.setattr(b, "exchange", leave)
    await loop.decide(ref, "approve")
    assert not b.submitted


async def test_alias_change_and_reconnect(sender, monkeypatch):
    wa, b, loop = sender
    with owner():
        ref = (await loop._execute(call())).pending_ref
    await wa.stop()
    await wa.resume_link()
    await loop.decide(ref, "approve")
    assert len(b.submitted) == 1
    with owner("again"):
        ref = (await loop._execute(call())).pending_ref
    exchange = b.exchange

    async def remap(frame):
        reply = await exchange(frame)
        if frame.payload.kind == "lookup":
            reply.payload.aliases[TEL].append("999@lid")
        return reply

    monkeypatch.setattr(b, "exchange", remap)
    await loop.decide(ref, "approve")
    assert len(b.submitted) == 1


async def test_background_review_and_name_redirect(sender):
    wa, b, loop = sender
    loop._policy = policy("allow")
    await wa.sync.receive(wa.access, message())
    other = "442025550102@s.whatsapp.net"
    await wa.sync.receive(wa.access, message(chat=other, author=other))
    b.people.append(Entity(1, "Alex", 1, [("whatsapp", TEL)]))
    ref = (await loop._execute(call("Alex"))).pending_ref
    assert ref and not b.submitted
    b.people[0].handles = [("whatsapp", number(other))]
    await loop.decide(ref, "approve")
    assert not b.submitted
    with owner():
        loop._policy = Policy(
            [
                AuthzRule(
                    tool_pattern="whatsapp__send",
                    param_pattern=other.split("@")[0],
                    decision="deny",
                )
            ]
        )
        assert (await loop._execute(call("Alex"))).status == "refused"
    assert not b.submitted


async def test_scheduled_recipient_and_first_request(sender, chat):
    from datetime import UTC, datetime, timedelta

    from aether.scheduler.jobs import ScheduledAction

    wa, b, loop = sender
    now = datetime.now(UTC)
    request = ToolCall(
        "job",
        "schedule_action",
        {
            "label": "Later",
            "tool_name": "whatsapp__send",
            "params": call().arguments,
            "run_at": (now + timedelta(hours=1)).isoformat(),
        },
    )
    with owner():
        assert (await loop._execute(request)).status == "refused"
        await wa.sync.receive(wa.access, message())
        ref = (await loop._execute(request)).pending_ref
    assert ref and not b.submitted
    await loop.decide(ref, "approve")
    (job,) = chat[2].scheduler.created
    assert job["payload"]["grant"]
    await wa.refresh_scope()
    action = ScheduledAction(id=1, status="running", created_at=now, **job)
    assert (await loop.execute_scheduled(action)).status == "refused"
    assert not b.submitted


async def test_attachment_ceiling(sender):
    from aether.connectors.attachments import MAX_ATTACHMENT_BYTES

    wa, b, loop = sender
    await wa.sync.receive(wa.access, message())
    loop._policy = policy("allow")
    with owner():
        file = await wa.sync.media.put(b"x" * MAX_ATTACHMENT_BYTES, filename="bounded.bin")
        assert (await loop._execute(call(text="", media_id=file.media_id))).status == "ok"
        (q,) = b.submitted
        assert not q.text and len(b.files[q.operation]) == MAX_ATTACHMENT_BYTES
        b.files.clear()
        large = await wa.sync.media.put(b"x" * (MAX_ATTACHMENT_BYTES + 1), filename="large.bin")
        assert (await loop._execute(call(text="", media_id=large.media_id))).status == "refused"
        assert not b.files and len(b.submitted) == 1


async def test_pipe_transport_loads_tool_and_quoted_approval_sends_once(sender, monkeypatch):
    from fakes import FakeProvider, FakeRegistry
    from test_whatsapp_owner import incoming, respond

    from aether.connectors.whatsapp.transport import PipeTransport
    from aether.llm.types import Turn

    wa, b, loop = sender
    bridge = PipeTransport()
    monkeypatch.setattr(bridge, "exchange", b.exchange)
    monkeypatch.setattr(wa, "_bridge", bridge)
    await loop._tools.refresh_connections()
    assert loop._tools.available("whatsapp.send")
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["whatsapp.send"]})]),
            Turn(tool_calls=[call()]),
            Turn(text="Review this request."),
            Turn(text="WhatsApp accepted the message."),
        ]
    )
    loop._providers = FakeRegistry(provider)
    await wa.sync.receive(wa.access, incoming(wa, "ask", "Send a WhatsApp message to " + TEL))
    await loop._tick()
    assert "whatsapp__send" not in {s.name for s in provider.calls[0][2]}
    assert "whatsapp__send" in {s.name for s in provider.calls[1][2]}
    (prompt,) = [q for q in b.sent if "First message" in q.text]
    assert TEL in prompt.text and "Synthetic text" in prompt.text and not b.submitted
    await respond(wa, prompt.operation)
    await respond(wa, prompt.operation, key="late")
    await respond(wa, prompt.operation, word="Approved", key="past")
    await respond(wa, b.submitted[0].operation, word="Approved", key="sent")
    await wa.sync.receive(wa.access, incoming(wa, "standalone", "Approved."))
    assert loop._queue.empty()
    assert not any("accepted the message" in q.text for q in b.sent)
    assert len(b.submitted) == 1 and b.submitted[0].chat == CHAT
    await wa.stop()
    await loop._tools.refresh_connections()
    assert not loop._tools.available("whatsapp.send")


async def test_stale_prepared_and_canonical_duplicates(sender):
    wa, b, loop = sender
    await wa.sync.receive(wa.access, message())
    loop._policy = policy("allow")
    b.people.append(Entity(1, "Alex", 1, [("whatsapp", TEL)]))
    with owner():
        assert (await loop._execute(call("Alex"))).status == "ok"
        assert (await loop._execute(call())).status == "ok"
    assert len(b.submitted) == 1
    with owner("changed"):
        prepared = await loop._tools.prepare(loop._tools.get("whatsapp.send"), call().arguments)
        await wa.refresh_scope()
        assert (await loop._execute(call(), prepared=prepared)).status == "refused"
    assert len(b.submitted) == 1
