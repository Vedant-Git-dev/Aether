"""Offline owner turns and shared approval decisions with real encrypted storage."""

import asyncio
import base64
from unittest.mock import AsyncMock

import pytest
from fakes import FakeProvider, FakeRegistry, FakeSurfaceConnector
from test_proactive_store import _claim, _make_store
from test_whatsapp_sync import ACCOUNT, CHAT, message
from test_whatsapp_sync import link as link
from test_write_claims import send, worker

from aether.authz.approvals import APPROVED, DENIED
from aether.config import Settings
from aether.connectors import Attachment, build_messaging_connectors
from aether.connectors.base import InboundMessage, MessagingConnector
from aether.connectors.whatsapp.protocol import Binding, OwnerFile, OwnerReply, Receipt
from aether.llm.types import Turn
from aether.memory.deliveries import Deliveries
from aether.memory.inbound import DbInboundStates
from aether.origin import owner_message, use_origin

pytestmark = pytest.mark.integration


def incoming(wa, key, text, **kwargs):
    chat = wa.identity.chat
    personal = chat == ACCOUNT
    return message(
        key,
        **{
            "chat": chat,
            "author": chat,
            "body": text,
            "origin": "live",
            "chat_type": "self" if personal else "direct",
            "direction": "outgoing" if personal else "incoming",
            "device": "primary" if personal else "external",
            **kwargs,
        },
    )


@pytest.fixture
async def chat(link, db, monkeypatch, request):
    wa, b, s = link
    await wa.disconnect()
    personal = getattr(request, "param", False)
    owner = ACCOUNT if personal else b.owner
    mode = "personal" if personal else "dedicated"
    wa.config.messaging.whatsapp.mode = mode
    wa.config.contacts.whatsapp.mode = "enforce"
    await wa.store.bind(
        Binding(
            mode=mode,
            account=ACCOUNT,
            owner=owner,
            destination=owner,
            confirmed=True,
            permission=1,
            mapping_revision=0,
        ),
        "synthetic",
    )
    b.sync = True
    b.sent = []
    b.data_file = bytearray()
    b.outcome = "accepted"
    exchange = b.exchange

    async def transport(frame):
        q = frame.payload
        if isinstance(q, OwnerFile):
            assert q.offset == len(b.data_file)
            b.data_file.extend(base64.b64decode(q.chunk))
        elif isinstance(q, OwnerReply):
            b.sent.append(q)
            if personal:
                await s.receive(wa.access, incoming(wa, q.operation, "/a echo"))
        else:
            return await exchange(frame)
        return frame.model_copy(
            update={
                "payload": Receipt(operation=q.operation, message_id=q.operation, outcome=b.outcome)
            }
        )

    monkeypatch.setattr(b, "exchange", transport)
    kit, writes = await worker(db, wa.store.cipher)
    loop = kit.loop
    loop._config = wa.config
    loop._config.messaging.telegram.owner_id = 1
    kit.connector.approval_destination = [1, "1"]
    loop._inbound_states = DbInboundStates(db, wa.store.cipher)
    loop._deliveries = Deliveries(db, wa.store.cipher)
    loop._surfaces.attach_deliveries(loop._deliveries)
    s.owner = wa.receive_owner
    loop._surfaces.add_connectors(
        build_messaging_connectors(
            Settings.without_env_file(),
            wa.config,
            approvals=loop._approvals,
            on_decision=loop.execute_decision,
            on_inbound=loop.handle_inbound,
            on_task_decision=AsyncMock(return_value=None),
            whatsapp=wa,
        )
    )
    await wa.resume_link()
    assert wa.chat_ready
    return wa, b, kit, writes


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_private_turn(chat, caplog):
    wa, b, kit, _ = chat
    loop = kit.loop
    provider = FakeProvider([Turn(text="/a synthetic answer")])
    loop._providers = FakeRegistry(provider)
    personal = wa.identity.owner == ACCOUNT
    prefix = "/a " if personal else ""

    async def receive(key, text, **kwargs):
        await wa.sync.receive(wa.access, incoming(wa, key, text, **kwargs))

    await receive("command", prefix + "synthetic question")
    await receive("command", prefix + "synthetic question")
    await receive("old", prefix + "ignored", origin="history")
    await receive("old", prefix + "ignored")
    await receive("unverified", prefix + "ignored", device="unknown")
    await receive("caption", prefix + "ignored", flags=["caption"])
    await receive("quoted", prefix + "ignored", reply_id="other", reply_author=CHAT)
    await loop.handle_inbound(
        InboundMessage("whatsapp", "owner", "ignored", "chat", message_id="fake")
    )
    if personal:
        for i, body in enumerate(
            ["note", "/aether request", "/ask request", " /a request", "/A request"]
        ):
            await receive(str(i), body)
    assert loop._queue.qsize() == 1
    await loop._tick()
    assert len(provider.calls) == 1 and loop._queue.empty()
    assert len(b.sent) == 1 and not kit.connector.sent
    (row,) = await loop._surfaces.deliveries.recent()
    assert (
        row.status == "sent"
        and row.message_id == b.sent[0].operation
        and row.destination == wa.approval_destination
    )
    assert all(value not in caplog.text for value in (ACCOUNT, b.owner, "synthetic question"))
    trace = kit.traces.created[-1]
    assert trace["label"] == "synthetic question"
    assert trace["payload"]["trigger"]["messages"][0]["surface"] == "whatsapp"
    assert trace["payload"]["trigger"]["messages"][0]["text"] == "synthetic question"
    assert trace["payload"]["reply"] == "/a synthetic answer"
    assert trace["payload"]["chat_refs"] == {"whatsapp": row.message_id}
    if personal:
        await receive("usage", "/a")
        assert "followed" in b.sent[-1].text
        await wa.stop()
        await wa.resume_link()
        await receive(row.message_id, "/a echo")
        assert loop._queue.empty()
    await receive("stale", prefix + "ignored")
    await wa.refresh_scope()
    await loop._tick()
    assert len(provider.calls) == 1


async def test_file_and_ambiguous_receipt(chat):
    wa, b, kit, _ = chat
    data = b"x" * 270000
    surfaces = kit.loop._surfaces
    refs = await surfaces.send_to_user(
        "caption",
        only={"whatsapp"},
        reply_to="first",
        attachment=Attachment("doc", "file.txt", "text/plain", data),
    )
    assert refs == {"whatsapp": b.sent[0].operation} and b.data_file == data
    assert b.sent[0].reply_id == "first" and b.sent[0].filename == "file.txt"
    b.outcome = "ambiguous"
    assert not await surfaces.send_to_user("uncertain", only={"whatsapp"})
    assert (await surfaces.deliveries.recent())[0].status == "abandoned"
    await kit.loop._redeliver_failed()
    assert len(b.sent) == 2


async def propose(kit, key):
    with use_origin(owner_message({"surface": "telegram", "message_ids": [key]})):
        call = send()
        call.arguments["subject"] = key
        return (await kit.loop._execute(call)).pending_ref


async def respond(wa, ref, word="Approve", key="answer", **kwargs):
    await wa.sync.receive(
        wa.access,
        incoming(
            wa, key, word, reply_id=ref, reply_author=kwargs.pop("reply_author", ACCOUNT), **kwargs
        ),
    )


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_shared_reviews(chat, db):
    wa, b, kit, writes = chat
    loop = kit.loop
    discord = FakeSurfaceConnector("discord")
    discord.approval_destination = [2, 123]
    loop._config.messaging.discord.owner_id = 2
    loop._surfaces.add_connectors([discord])
    first = await propose(kit, "first")
    second = await propose(kit, "second")
    assert (
        len(kit.connector.approvals_presented)
        == len(discord.approvals_presented)
        == len(b.sent)
        == 2
    )
    ref = b.sent[0].operation
    row = await db.fetchrow("SELECT * FROM whatsapp_prompts WHERE approval_id=$1", first)
    assert ref.encode() not in row["record_enc"] and ACCOUNT.encode() not in row["record_enc"]
    old = wa.approval_destination
    await wa.stop()
    await wa.resume_link()
    assert wa.approval_destination == old
    for i, args in enumerate(
        [
            {"flags": ["edited"]},
            {"flags": ["forwarded"]},
            {"reply_author": CHAT},
            {"origin": "replay"},
            {"word": "yes"},
            {"word": "Approve now"},
            {"word": "/a Approve"},
        ]
    ):
        await respond(wa, ref, key=str(i), **args)
    await respond(wa, None, key="standalone")
    await respond(wa, "fake", key="fake")
    await respond(wa, ref, "Details", "read")
    assert "first" in b.sent[-1].text and "sam@example.invalid" in b.sent[-1].text
    assert loop._queue.empty() and len(await loop._approvals.list_pending()) == 2 and not writes
    await respond(wa, ref, " aPProve ")
    assert len(writes) == 1 and (await loop._approvals.get(first)).decided_by == "whatsapp"
    await respond(wa, ref, "Deny", "late")
    assert "already" in b.sent[-1].text
    await respond(wa, b.sent[1].operation, "Deny", "deny")
    assert (await loop._approvals.get(second)).status == DENIED
    assert not await db.fetchval("SELECT count(*) FROM whatsapp_prompts")
    assert len(writes) == 1 and (await loop._audit.verify_chain()).ok


async def test_race(chat):
    wa, b, kit, writes = chat
    loop = kit.loop
    item = await propose(kit, "race")
    telegram = MessagingConnector(
        enabled=True, approvals=loop._approvals, on_decision=loop.execute_decision
    )
    telegram.name = "telegram"
    await asyncio.gather(
        respond(wa, b.sent[0].operation),
        telegram._decide(item, DENIED),
        loop.decide(item, "approve"),
    )
    winner = await loop._approvals.get(item)
    assert winner.decided_by in ("whatsapp", "telegram", "user")
    assert len(writes) == int(winner.decided_by != "telegram")
    assert not await loop._approvals.list_pending()
    print("Winning surface", winner.decided_by, "fake writes", len(writes))


async def test_unbound_replaced_and_expired(chat, db, monkeypatch):
    wa, b, kit, writes = chat
    approvals = kit.loop._approvals
    with monkeypatch.context() as patch:
        patch.setattr(wa, "_bind", AsyncMock(side_effect=RuntimeError))
        item = await propose(kit, "lost")
    assert kit.connector.approvals_presented
    await respond(wa, b.sent[0].operation)
    assert not await approvals.decide(item, APPROVED, decided_by="whatsapp")
    await wa.present_approval(item, "review")
    replaced = b.sent[-1].operation
    await wa.present_approval(item, "review")
    latest = b.sent[-1].operation
    await respond(wa, replaced, key="old")
    assert (await approvals.get(item)).status == "pending"
    await db.execute("UPDATE pending_approvals SET expires_at=now() WHERE id=$1", item)
    await respond(wa, latest, key="expired")
    assert not writes and await approvals.expire_overdue() == 1
    assert not await db.fetchval("SELECT count(*) FROM whatsapp_prompts")


async def test_task_is_not_approval(chat, db):
    wa, b, kit, writes = chat
    item = await propose(kit, "pending")
    store = _make_store(db)
    task = await _claim(
        store,
        skill="research",
        key="one",
        label="sample",
        opportunity={},
        day="2026-10-17",
    )
    await store.finish(task.id, "A result")
    await wa.present_result(task.id, "A result", ("approve", "discard"))
    ref = b.sent[-1].operation
    await respond(wa, ref, "Revise", "invalid")
    wa._on_task_decision.assert_not_called()
    await respond(wa, ref, "Approve", "valid")
    wa._on_task_decision.assert_awaited_once_with(task.id, "approve")
    assert not writes and (await kit.loop._approvals.get(item)).status == "pending"
    await wa.disconnect()
    assert not await db.fetchval("SELECT count(*) FROM whatsapp_prompts")


async def test_private_file_stays_in_requesting_chat(chat):
    from test_native_tools import NativeKit

    from aether.llm.types import ToolCall

    wa, b, kit, _ = chat
    loop = kit.loop
    loop._media = wa.sync.media
    from aether.scope import use_scope

    loop._surfaces.messaging = wa.config.messaging
    loop._tools = NativeKit(media=loop._media, surfaces=loop._surfaces).registry
    file = await loop._media.put(b"sample document", filename="sample.txt", origin="workspace")
    await wa.sync.receive(wa.access, incoming(wa, "request", "share the file"))
    origin = loop._message_origin(loop._queue.get_nowait())
    with use_origin(origin), use_scope(loop._surfaces.endpoint(wa)):
        result = await loop.execute_tool(
            ToolCall("s", "media__share", {"media_id": file.media_id, "text": "private caption"})
        )
    assert result.status == "ok", result.content
    assert not kit.connector.approvals_presented and not await loop._approvals.list_pending()
    assert b.data_file == b"sample document" and not kit.connector.sent


async def test_panel_only_and_incomplete_reviews(chat, db):
    from aether.origin import panel_action

    wa, b, kit, writes = chat
    with use_origin(panel_action()):
        item = (await kit.loop._execute(send())).pending_ref
    assert item and not b.sent and not kit.connector.approvals_presented
    await propose(kit, "x" * 31000)
    assert len(b.sent) == 1 and "panel" in b.sent[0].text
    assert not await db.fetchval("SELECT count(*) FROM whatsapp_prompts")
    await respond(wa, b.sent[0].operation)
    assert not writes


async def test_unlink_and_stale_delivery(chat, db):
    wa, b, kit, writes = chat
    ref = await propose(kit, "stale")
    prompt = b.sent[0].operation
    binding = wa._lease.binding
    deliveries = kit.loop._surfaces.deliveries
    failed = await deliveries.record_queued(
        "whatsapp", "previous reply", destination=wa.approval_destination
    )
    await deliveries.mark_failed(failed.id, "offline")
    await wa.disconnect()
    await wa.store.bind(binding, "synthetic")
    await wa.resume_link()
    await kit.loop._redeliver_failed()
    assert (await deliveries.get(failed.id)).status == "abandoned" and len(b.sent) == 1
    await respond(wa, prompt)
    assert (await kit.loop._approvals.get(ref)).status == "pending" and not writes
    assert not await db.fetchval("SELECT count(*) FROM whatsapp_prompts")


async def test_current_policy_wins(chat):
    from aether.authz.policy import Policy
    from aether.config import AuthzRule

    wa, b, kit, writes = chat
    item = await propose(kit, "changed")
    kit.loop._policy = Policy([AuthzRule(tool_pattern=".*", decision="deny")])
    await respond(wa, b.sent[0].operation)
    assert not writes and (await kit.loop._approvals.get(item)).status == "failed"


async def test_prompt_reindex_and_swap(chat, db):
    from aether.connectors.whatsapp.store import RecoveryRequired
    from aether.memory.seal_migrate import retokenize

    wa, b, kit, writes = chat
    one = await propose(kit, "one")
    two = await propose(kit, "two")
    await wa.stop()
    await db.execute(
        "UPDATE whatsapp_prompts SET lookup_token=decode('12','hex') WHERE approval_id=$1", one
    )
    (result,) = await retokenize(db, wa.store.cipher, tables={"whatsapp_prompts"})
    assert result.updated == 2 and not result.failed
    await wa.resume_link()
    await respond(wa, b.sent[0].operation, "Details", "read")
    assert "sam@example.invalid" in b.sent[-1].text
    await db.execute(
        "UPDATE whatsapp_prompts SET record_enc=(SELECT record_enc FROM whatsapp_prompts WHERE approval_id=$1) WHERE approval_id=$2",
        two,
        one,
    )
    with pytest.raises(RecoveryRequired):
        await respond(wa, b.sent[0].operation)
    assert not writes


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_status_uses_private_command_parser(chat):
    wa, b, kit, _ = chat
    text = "/a /status" if wa.identity.owner == ACCOUNT else "/status"
    await wa.sync.receive(wa.access, incoming(wa, "status", text))
    await kit.loop._tick()
    assert len(b.sent) == 1 and "no approvals waiting" in b.sent[0].text
    assert not kit.connector.sent and not await kit.loop._inbound_states.pending()


@pytest.mark.parametrize("chat", [True], indirect=True)
async def test_private_follow_up_and_contact_recall(chat, monkeypatch):
    from aether.agent.tools import register_native_tools
    from aether.llm.types import ToolCall

    wa, b, kit, _ = chat
    wa.config.contacts.whatsapp.mode = "off"
    await wa.refresh_scope()
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=AsyncMock(),
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=kit.loop._surfaces,
        capture_box=kit.capture_box,
        whatsapp=wa,
    )
    kit.loop._events.whatsapp = wa.sync
    await wa.sync.receive(wa.access, message(timestamp=300, body="synthetic latest"))
    await wa.sync.receive(wa.access, message("older", timestamp=100, body="synthetic older"))
    other = "12025550109@s.whatsapp.net"
    await wa.sync.receive(wa.access, message("nameless", chat=other, author=other))
    assert {"handle": "+12025550109", "label": ""} in await wa.contacts(include_chats=True)
    monkeypatch.setattr(
        wa, "contacts", AsyncMock(return_value=[{"handle": "+12025550102", "label": "Sam Hill"}])
    )
    assert (await wa.sync.search("Sam", 1))[0].payload["text"] == "synthetic latest"
    assert len(await wa.sync.search("+1 (202) 555-0102")) == 2
    provider = FakeProvider(
        [
            Turn(text="Which service?"),
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="search", name="memory_search", arguments={"query": "WhatsApp: Sam"}
                    )
                ],
            ),
            Turn(text="synthetic private answer"),
        ]
    )
    kit.loop._providers = FakeRegistry(provider)
    await wa.sync.receive(wa.access, incoming(wa, "start", "/a What did Sam say?"))
    await kit.loop._tick()
    ref = b.sent[-1].operation
    await respond(wa, "unknown", "ignore", key="unknown")
    await respond(wa, ref, "on WhatsApp", key="follow")
    assert kit.loop._queue.qsize() == 1
    await kit.loop._tick()
    assert "What did Sam say?" in str(provider.calls[1][1])
    assert "Which service?" in str(provider.calls[1][1])
    assert "synthetic latest" in str(provider.calls[2][1])
    assert "synthetic private answer" not in str(wa.sync.dialogue)
    await respond(wa, ref, "/a more", key="prefixed")
    assert kit.loop._queue.get_nowait().reply_to_id == ref
    wa.config.contacts.whatsapp.mode = "enforce"
    await wa.refresh_scope()
    assert not wa.sync.dialogue and not await wa.sync.search("Sam")
    await respond(wa, ref, "ignore", key="after")
    assert kit.loop._queue.empty()


async def test_unlink_during_generation_discards_private_reply(chat):
    wa, bridge, kit, _ = chat

    class Disconnect(FakeProvider):
        async def complete(self, *args, **kwargs):
            answer = await super().complete(*args, **kwargs)
            await wa.disconnect()
            return answer

    provider = Disconnect([Turn(text="private-marker")])
    kit.loop._providers = FakeRegistry(provider)
    await wa.sync.receive(wa.access, incoming(wa, "live", "question-marker"))
    await kit.loop._tick()
    assert len(provider.calls) == 1
    assert not bridge.sent and not kit.connector.sent and not kit.loop._resumes
    assert "marker" not in str(kit.traces.created)
    assert not await kit.loop._surfaces.deliveries.recent()
