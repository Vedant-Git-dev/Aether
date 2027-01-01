"""Offline owner turns and shared approval decisions with real encrypted storage."""

import asyncio
import base64
from unittest.mock import AsyncMock

import pytest
from fakes import FakeProvider, FakeRegistry
from test_proactive_store import _claim, _make_store
from test_whatsapp_sync import ACCOUNT, CHAT, file, message
from test_whatsapp_sync import link as link
from test_write_claims import send, worker

from aether.authz.approvals import APPROVED, DENIED
from aether.config import Settings
from aether.connectors import Attachment, build_messaging_connectors
from aether.connectors.attachments import AttachmentProcessor
from aether.connectors.base import InboundMessage, MessagingConnector
from aether.connectors.whatsapp.protocol import Binding, OwnerFile, OwnerReply, Receipt
from aether.connectors.whatsapp.sync import Exchange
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
                await s.receive(wa.access, incoming(wa, q.operation, "/a echo", device="linked"))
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
async def test_owner_quoted_file_and_resend(chat):
    wa, b, kit, _ = chat
    provider = FakeProvider([Turn(text="A short note")])
    kit.loop._providers = FakeRegistry(provider)
    kit.loop._attachments = AttachmentProcessor(kit.loop._providers, kit.events)
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""

    async def reply(key, quote):
        msg = incoming(
            wa,
            key,
            prefix + "follow this",
            reply_id="original",
            reply_author=wa.identity.owner,
            quote=quote,
        )
        await wa.sync.receive(wa.access, msg)
        await kit.loop._tick()

    await reply("first", {"text": "Draft this", "file": file(b.data)})
    assert len(provider.calls) == 1
    prompt = provider.calls[0][1][-1].text
    assert "sender: owner" in prompt
    assert "Draft this" in prompt and b.data.decode() in prompt and prompt.endswith("follow this")
    assert b.fetches == [0]
    assert b.data.decode() not in str(kit.traces.created) and "Draft this" not in str(
        kit.traces.created
    )
    assert wa.sync.previous_reply(b.sent[-1].operation) == ""
    await reply("second", {"file": file(b"different")})
    assert "resend" in b.sent[-1].text and "file" in b.sent[-1].text
    await reply("third", None)
    assert "resend" in b.sent[-1].text and "message" in b.sent[-1].text
    assert len(provider.calls) == 1 and not kit.connector.sent


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_whatsapp_quote_sender_with_shared_or_separate_accounts(chat):
    wa, _, kit, _ = chat
    personal = wa.identity.owner == ACCOUNT
    prefix = "/a " if personal else ""
    # An ID shaped like Aether's isn't proof in Message yourself.
    ref = "3EB0" + "A" * 18
    for key, expected in [("unseen", "unknown" if personal else "Aether"), ("known", "Aether")]:
        if key == "known":
            wa.sync.dialogue.append(Exchange("question", ref, "earlier request", ""))
        await wa.sync.receive(
            wa.access,
            incoming(
                wa,
                key,
                prefix + "who sent this?",
                reply_id=ref,
                reply_author=ACCOUNT,
                quote={"text": "quoted content"},
            ),
        )
        queued = kit.loop._queue.get_nowait()
        assert queued.reply_sender == expected
        assert queued.reply_to_text == "quoted content"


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
    await receive("wrong-device", prefix + "ignored", device="external" if personal else "linked")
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
    first = await propose(kit, "first")
    second = await propose(kit, "second")
    assert len(kit.connector.approvals_presented) == len(b.sent) == 2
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
    await respond(
        wa, ref, " aPProve ", device="linked" if wa.identity.owner == ACCOUNT else "external"
    )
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
            Turn(tool_calls=[ToolCall(id="open", name="request_tools")]),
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
    assert "sender: Aether" in provider.calls[1][1][-1].text
    assert "synthetic latest" in str(provider.calls[3][1])
    assert wa.sync.dialogue[-1].answer == ""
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


@pytest.mark.parametrize("chat", [True], indirect=True)
@pytest.mark.parametrize("idle_first", [True, False])
@pytest.mark.parametrize("device", ["primary", "linked"])
async def test_first_self_command_after_live_sync(chat, caplog, idle_first, device):
    from aether.connectors.whatsapp.protocol import Idle

    wa, b, kit, _ = chat
    request = incoming(wa, "sample", "/a /status", device=device)
    b.live = False
    await wa.refresh_scope()
    assert not wa.chat_ready and not wa.summary()["ready"]
    if idle_first:
        # An older installed bridge can still report the former restriction.
        b.inbox.append(Idle(live=True, notice="linked_device"))
        async with asyncio.timeout(3):
            while not wa.problem:
                await asyncio.sleep(0.01)
        assert wa.chat_ready and "Reinstall Aether" in wa.summary()["problem"]
    b.inbox.append(request)
    async with asyncio.timeout(3):
        while kit.loop._queue.empty():
            await asyncio.sleep(0.01)
    assert wa.chat_ready and not wa.problem
    await kit.loop._tick()
    assert len(b.sent) == 1 and "no approvals waiting" in b.sent[0].text
    assert ACCOUNT not in caplog.text and "/a /status" not in caplog.text


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_natural_followups_keep_the_quote_and_distinguish_apps(chat):
    from test_agent_loop import _event

    wa, b, kit, writes = chat
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""
    note = "Replace the confirmation button with a natural reply."
    explanation = "The note proposes a change to confirmations."
    provider = FakeProvider(
        [
            Turn(text=text)
            for text in [explanation, "In other words", "A different topic", "Original thread"]
        ]
    )
    kit.loop._providers = FakeRegistry(provider)
    mail = _event(1)
    mail.payload.update(subject="Refund reminder", sender="Jordan Smith")
    calendar = _event(2, source="calendar")
    calendar.payload.update(summary="Atlas kickoff with Jordan", description="Friday afternoon")
    kit.context.context.events = [mail, calendar]

    async def ask(key, text, **kwargs):
        await wa.sync.receive(wa.access, incoming(wa, key, prefix + text, **kwargs))
        await kit.loop._tick()
        return "\n".join(m.text for m in provider.calls[-1][1])

    first = await ask(
        "first",
        "what's this",
        reply_id="note",
        reply_author=wa.identity.owner,
        quote={"text": note},
    )
    ref = b.sent[-1].operation
    assert note in first and "sender: owner" in first and "Refund" not in first
    second = await ask("second", "what it means?")
    assert note in second and explanation in second and "what's this" in second
    assert "Refund" not in second and "Atlas" not in second
    assert second.endswith("what it means?")
    assert note not in str(kit.traces.created) and explanation not in str(kit.traces.created)
    third = await ask("third", "When is the Atlas kickoff with Jordan Smith?")
    assert "Friday afternoon" in third and "background from calendar" in third
    assert "Refund" not in third and third.endswith("Jordan Smith?")
    assert wa.sync.dialogue[-1].background == ("calendar",)
    assert wa.sync.dialogue[-1].checked == ()
    # Direct replies select the actual message, even after a topic change.
    fourth = await ask(
        "fourth",
        "Would that make the flow easier for a new user?",
        device="linked" if wa.identity.owner == ACCOUNT else "external",
        reply_id=ref,
        reply_author=ACCOUNT,
    )
    assert note in fourth and explanation in fourth and "Atlas" not in fourth
    assert len(provider.calls) == len(b.sent) == 4 and not writes and not kit.connector.sent


async def test_return_to_named_topic_keeps_complete_exchange_and_newest_turn(chat):
    wa, b, kit, _ = chat
    provider = FakeProvider([Turn(text="Welcome back"), Turn(text="Fresh session")])
    kit.loop._providers = FakeRegistry(provider)
    wa.sync.dialogue.append(
        Exchange(
            "a", "b", "What's this?", "Handle storage limits", "x", "Neon database quotas", "owner"
        )
    )
    for i in range(6):
        wa.sync.dialogue.append(Exchange(f"q{i}", f"a{i}", f"question {i}", f"answer {i}"))
    await wa.sync.receive(wa.access, incoming(wa, "first", "Back to Neon, what if that fills up?"))
    await kit.loop._tick()
    history = "\n".join(m.text for m in provider.calls[0][1])
    assert "Neon database quotas" in history and "Handle storage limits" in history
    assert "question 5" in history and "answer 5" in history and "question 0" not in history
    assert len(wa.sync.dialogue) == 8
    await wa.stop()
    await wa.resume_link()
    await wa.sync.receive(wa.access, incoming(wa, "second", "Any other options?"))
    await kit.loop._tick()
    assert len(b.sent) == 2
    assert "Neon" not in str(provider.calls[1][1]) and "answer 5" not in str(provider.calls[1][1])


async def test_whatsapp_followup_retrieves_linked_app_evidence(chat):
    from test_topics import EARLIER, FOLLOWUP, pipeline, records

    wa, _, kit, _ = chat
    kit.loop._query_pipeline = pipeline(records())
    provider = FakeProvider([Turn(text="Bring the prototype.")])
    kit.loop._providers = FakeRegistry(provider)
    wa.sync.dialogue.append(Exchange("before", "reply", EARLIER, "Good luck."))
    await wa.sync.receive(wa.access, incoming(wa, "follow", FOLLOWUP))
    await kit.loop._tick()
    context = "\n".join(m.text for m in provider.calls[0][1])
    assert "Bring the working prototype" in context and "Lamp refund" not in context
    assert "private conversation" not in context and "another account" not in context
    assert context.endswith(FOLLOWUP)


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_encrypted_owner_document_followup_after_restart(chat, db):
    from dataclasses import replace

    from aether.memory.indexes import MemoryIndex
    from aether.scope import upload_scope, use_scope

    wa, b, kit, _ = chat
    s = wa.sync
    loop = kit.loop
    loop._events = s.events
    provider = FakeProvider(
        [
            Turn(text="Your slot is Monday"),
            Turn(text="Ari has a Tuesday slot"),
            Turn(text="Other topic"),
        ]
    )
    loop._providers = FakeRegistry(provider)
    loop._attachments = AttachmentProcessor(loop._providers, s.events, media=s.media)
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""
    b.data = (
        b"Lab schedule\nJamie: Monday\n"
        + b"Other sessions\n" * 350
        + b"Alexandra: Tuesday afternoon"
    )
    await s.receive(
        wa.access,
        incoming(
            wa,
            "first",
            prefix + "Which lab slot is mine?",
            reply_id="doc",
            reply_author=wa.identity.owner,
            quote={"file": file(b.data)},
        ),
    )
    await loop._tick()
    assert await db.fetchval("SELECT count(*) FROM media_blobs") == 1
    assert await db.fetchval("SELECT count(*) FROM events") == 1
    assert b"Alexandra" not in await db.fetchval("SELECT payload_enc FROM events")
    assert b"Alexandra" not in await db.fetchval("SELECT bytes_enc FROM media_blobs")
    await wa.stop()
    s.events._index = MemoryIndex()
    await s.events._index.rebuild(db, wa.store.cipher)
    await wa.resume_link()
    await s.receive(wa.access, incoming(wa, "next", prefix + "And for Alexandra?"))
    await loop._tick()
    assert "Alexandra: Tuesday afternoon" in provider.calls[1][1][-1].text
    assert "Which lab slot is mine?" in provider.calls[1][1][-1].text
    assert "Alexandra: Tuesday afternoon" not in str(kit.traces.created)
    await s.receive(wa.access, incoming(wa, "other", prefix + "Look up the weather in Madrid"))
    await loop._tick()
    assert "Tuesday afternoon" not in str(provider.calls[2][1])
    scope = loop._surfaces.endpoint(wa)
    with use_scope(scope), upload_scope():
        rows = await s.events.recent_uploads()
        assert len(rows) == 1
        assert (await s.media.get(rows[0].payload["media_id"])).data == b.data
    for changed in (
        replace(scope, account="other"),
        replace(scope, link=scope.link + 1),
        replace(scope, owner="other"),
    ):
        with use_scope(changed), upload_scope():
            assert not await s.events.recent_uploads()
            assert await s.media.get(rows[0].payload["media_id"]) is None


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_direct_whatsapp_upload_never_runs_caption(chat, db):
    wa, b, kit, writes = chat
    s = wa.sync
    kit.loop._events = s.events
    provider = FakeProvider([])
    kit.loop._providers = FakeRegistry(provider)
    kit.loop._attachments = AttachmentProcessor(kit.loop._providers, s.events, media=s.media)
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""
    for i in range(2):
        await s.receive(
            wa.access,
            incoming(wa, str(i), prefix + "approve", flags=["caption"], attachments=[file(b.data)]),
        )
        await kit.loop._tick()
    assert not provider.calls and not writes
    assert len(b.sent) == 2 and all("File saved" in m.text for m in b.sent)
    assert await db.fetchval("SELECT count(*) FROM media_blobs") == 1
    assert await db.fetchval("SELECT count(*) FROM whatsapp_messages") == 0
    provider.turns.append(Turn(text="It's a text file."))
    await s.receive(wa.access, incoming(wa, "next", prefix + "What is this?"))
    await kit.loop._tick()
    assert b.data.decode() in provider.calls[0][1][-1].text


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_table_followups_keep_file_and_verify_visible_room_numbers(chat):
    from test_query_pipeline_loop import _pipeline

    wa, b, kit, _ = chat
    loop = kit.loop
    loop._events = wa.sync.events
    loop._query_pipeline = _pipeline()
    answers = [
        "Jamie is in room 81051.",
        "Here are the four sessions.",
        "Taylor 82052, Casey 83053, Robin 84054, Jordan 85055.",
        "Room numbers: 82052, 83053, 84054, 85055.",
        "New subject.",
    ]
    provider = FakeProvider([Turn(text=answer) for answer in answers])
    loop._providers = FakeRegistry(provider)
    loop._attachments = AttachmentProcessor(loop._providers, wa.sync.events, media=wa.sync.media)
    b.data = (
        "Lab schedule: Name | Room No.\nJamie | 81051\n"
        + "".join(
            "Regular lab session\n" * 130 + line + "\n"
            for line in ("Taylor | 82052", "Casey | 83053", "Robin | 84054", "Jordan | 85055")
        )
    ).encode()
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""

    async def ask(i, text, **kw):
        await wa.sync.receive(wa.access, incoming(wa, str(i), prefix + text, **kw))
        await loop._tick()
        assert len(provider.calls) == i and b.sent[-1].text == answers[i - 1]
        return provider.calls[-1][1][-1].text

    await ask(
        1,
        "Jamie's room number?",
        reply_id="schedule",
        reply_author=wa.identity.owner,
        quote={"file": file(b.data)},
    )
    for i, text in enumerate(
        ["and for taylor, casey, robin and jordan?", "numbers?", "where are their room nos?"], 2
    ):
        prompt = await ask(i, text)
        for number in ("82052", "83053", "84054", "85055"):
            assert number in prompt
        assert "81051" not in str(kit.traces.created)
    assert "Lab schedule" not in await ask(5, "Check the weather for Madrid")


def with_history(wa, kit, db, embedder=None):
    from aether.agent.tools import register_native_tools
    from aether.chat import ChatHistory
    from aether.memory.storage import MemoryAccess

    loop = kit.loop
    loop.memory_access = MemoryAccess(db, wa.store.cipher)
    loop._transcript = ChatHistory(db, wa.store.cipher, embedder=embedder)
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=AsyncMock(),
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=loop._surfaces,
        capture_box=kit.capture_box,
        whatsapp=wa,
        transcript=loop._transcript,
    )
    return loop


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_owner_history_across_reconnect_and_followup(chat, db):
    from aether.chat import ChatHistory

    wa, b, kit, _ = chat
    loop = with_history(wa, kit, db)
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""
    provider = FakeProvider(
        [Turn(text=t) for t in ["One letter and four digits.", "Yes.", "I found it.", "No match."]]
    )
    loop._providers = FakeRegistry(provider)

    async def ask(key, text):
        await wa.sync.receive(wa.access, incoming(wa, key, prefix + text))
        await loop._tick()
        return "\n".join(m.text for m in provider.calls[-1][1])

    await ask("start", "My enrollment number is M7241. What format is that?")
    assert len(b.sent) == 1
    rows = await db.fetch("SELECT payload_enc FROM chat_messages")
    assert len(rows) == 2 and all(b"M7241" not in r[0] for r in rows)
    assert not await loop._transcript.recent()
    assert not await db.fetchval("SELECT count(*) FROM memory_chunks")
    await wa.stop()
    loop._transcript = ChatHistory(db, wa.store.cipher)
    await wa.resume_link()
    assert not wa.sync.dialogue
    first = await ask("question", "do we had any discussion on enrollment nos?")
    assert "M7241" in first and "One letter" in first
    assert "M7241" in await ask("follow", "What was it?")
    assert "M7241" not in str(kit.traces.created[-2:])
    (item,) = await wa.sync.history()
    assert item["owner_history"] and item["count"] == 6
    assert await wa.sync.delete(item["id"]) == 6
    assert not await wa.sync.history()
    assert "M7241" not in await ask("after", "Did we discuss enrollment?")


async def test_owner_history_filtered_search_and_lexical_fallback(chat, db):
    from types import SimpleNamespace

    from aether.llm.types import ToolCall

    wa, _, kit, _ = chat
    embedder = SimpleNamespace(model="fake", embed=AsyncMock(return_value=[[1.0, 0.0]]))
    loop = with_history(wa, kit, db, embedder)

    def search(query):
        return Turn(
            tool_calls=[
                ToolCall(query, "memory__search", {"source": "conversation", "query": query})
            ]
        )

    provider = FakeProvider(
        [
            Turn(text="Cedar"),
            search("venue"),
            Turn(text="Cedar."),
            search("Orion"),
            Turn(text="Found again."),
        ]
    )
    loop._providers = FakeRegistry(provider)

    async def ask(key, text):
        await wa.sync.receive(wa.access, incoming(wa, key, text))
        await loop._tick()

    await ask("start", "Orion location?")
    await wa.stop()
    await wa.resume_link()
    await ask("semantic", "Find venue")
    assert "Cedar" in repr(provider.calls[2][1])
    assert "Cedar" not in repr(kit.traces.created[-1])
    await wa.stop()
    await wa.resume_link()
    embedder.embed.side_effect = OSError()
    await ask("word", "Find the project")
    assert "Cedar" not in repr(provider.calls[-2][1])
    assert "Cedar" in repr(provider.calls[-1][1])


async def test_owner_history_isolated_and_rechecked(chat, db):
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    from aether.chat.search import TranscriptQuery
    from aether.memory.access import at_revision
    from aether.scope import AccessChanged, use_scope

    wa, _, kit, _ = chat
    loop = with_history(wa, kit, db)
    loop._providers = FakeRegistry(
        FakeProvider([Turn(text="Room number 213"), Turn(text="Private quote")])
    )
    await wa.sync.receive(wa.access, incoming(wa, "one", "Orion venue?"))
    await loop._tick()
    await wa.sync.receive(
        wa.access,
        incoming(
            wa,
            "two",
            "Explain this",
            reply_id="note",
            reply_author=wa.identity.owner,
            quote={"text": "private text"},
        ),
    )
    await loop._tick()
    assert await db.fetchval("SELECT count(*) FROM chat_messages") == 2
    home = loop._surfaces.endpoint(wa)

    async def search():
        return await loop._transcript.search(
            TranscriptQuery.parse({"query": "Orion"}, ZoneInfo("UTC")), exclude=set(), semantic={}
        )

    with at_revision(0):
        for scope in (
            replace(home, link=home.link + 1),
            replace(home, account="other"),
            replace(home, owner="other", conversation="other"),
        ):
            with use_scope(scope, AsyncMock(return_value=True), whatsapp_history=True):
                assert not await search()
                assert not await loop._transcript.whatsapp_window()
        with use_scope(home, AsyncMock(return_value=True)):
            assert not await search()
            assert not await loop._transcript.whatsapp_window()
        with (
            use_scope(home, AsyncMock(side_effect=[True, False]), whatsapp_history=True),
            pytest.raises(AccessChanged),
        ):
            await search()
        with use_scope(home, AsyncMock(return_value=True), whatsapp_history=True):
            assert "213" in await search()
            assert [r["text"] for r in await loop._transcript.whatsapp_window()] == [
                "Orion venue?",
                "Room number 213",
            ]
            with at_revision(1):
                assert not await search()
                assert not await loop._transcript.whatsapp_window()


async def test_discussion_scaffolding_does_not_displace_named_topic(chat):
    wa, _, _, _ = chat
    wa.sync.dialogue.append(Exchange("a", "b", "Orion venue?", "Cedar"))
    wa.sync.dialogue.append(Exchange("c", "d", "Any discussion about lunch?", "Not yet"))
    for n in range(4):
        wa.sync.dialogue.append(Exchange(str(n), str(n + 4), "Next item?", "Next"))
    question = InboundMessage("whatsapp", "owner", "Any discussion on Orion?", "chat")
    assert wa.sync.conversation(question)[0].answer == "Cedar"


@pytest.mark.parametrize("choice", ["history", "private"])
async def test_whatsapp_respects_shared_memory_controls(chat, db, choice):
    from aether.memory.access import LEGACY

    wa, _, kit, _ = chat
    loop = with_history(wa, kit, db)
    provider = FakeProvider([Turn(text="Cedar")])
    loop._providers = FakeRegistry(provider)
    await wa.sync.receive(wa.access, incoming(wa, "first", "Where is the Orion meeting?"))
    await loop._tick()
    assert await db.fetchval("SELECT count(*) FROM chat_messages") == 2
    async with loop.memory_access.change(LEGACY.model_copy(update={choice: choice == "private"})):
        pass
    await wa.sync.receive(wa.access, incoming(wa, "paused", "Did we discuss Orion?"))
    await loop._tick()
    assert len(provider.calls) == 1
    assert await db.fetchval("SELECT count(*) FROM chat_messages") == 2


@pytest.mark.parametrize(("kind", "prefix"), [("image", b"\xff\xd8\xff"), ("video", b"....ftyp")])
async def test_large_quote_uses_media_and_caption(chat, kind, prefix):
    wa, b, kit, _ = chat
    b.data = prefix + bytes(4 * 1024 * 1024)
    vision = FakeProvider([Turn(text="Revised count: 26")])
    answer = FakeProvider([Turn(text="182")])
    kit.loop._providers = FakeRegistry(answer)
    kit.loop._attachments = AttachmentProcessor(FakeRegistry(vision), kit.events)
    await wa.sync.receive(
        wa.access,
        incoming(
            wa,
            "question",
            "what about seven units?",
            reply_id="estimate",
            reply_author=wa.identity.owner,
            quote={"text": "estimate", "file": file(b.data)},
        ),
    )
    await kit.loop._tick()
    seen = vision.calls[0][1][-1]
    assert "estimate" in seen.text and any(
        getattr(block, "media_type", "").startswith(kind + "/")
        and base64.b64decode(block.data_b64) == b.data
        for block in seen.blocks
    )
    prompt = answer.calls[0][1][-1].text
    assert "Revised count: 26" in prompt and "seven units" in prompt


async def test_unavailable_quote_does_not_discard_caption(chat):
    wa, _, kit, _ = chat
    answer = FakeProvider([Turn(text="Only the caption is available.")])
    kit.loop._providers = FakeRegistry(answer)
    await wa.sync.receive(
        wa.access,
        incoming(
            wa,
            "question",
            "which project?",
            reply_id="receipt",
            reply_author=wa.identity.owner,
            quote={"text": "blue project", "missing_file": True},
        ),
    )
    await kit.loop._tick()
    prompt = answer.calls[0][1][-1].text
    assert "blue project" in prompt and "could not be read" in prompt


@pytest.mark.parametrize("kind, prefix", [("video", b"....ftyp"), ("image", b"\xff\xd8\xff")])
@pytest.mark.parametrize("chat", [True], indirect=True)
async def test_media_followup_keeps_actual_type_not_old_interview_email(chat, kind, prefix):
    from test_query_pipeline_loop import _pipeline

    wa, b, kit, _ = chat
    loop = kit.loop
    loop._events = wa.sync.events
    loop._query_pipeline = _pipeline((1, 1, "Video interview: shortlisted by the HR team"))
    wa.sync.dialogue.append(
        Exchange("old", "old-answer", "What about this email?", "Shortlisted by the HR team")
    )
    answers = FakeProvider(
        [
            Turn(text="A robot demonstration."),
            Turn(text="Yes."),
            Turn(text="A robot."),
            Turn(text="A job interview."),
        ]
    )
    loop._providers = FakeRegistry(answers)
    vision = FakeProvider([Turn(text="A student demonstrates a robot in a red jersey.")])
    loop._attachments = AttachmentProcessor(
        FakeRegistry(vision), wa.sync.events, media=wa.sync.media
    )
    b.data = prefix + b"test"

    async def ask(key, question, **kwargs):
        await wa.sync.receive(wa.access, incoming(wa, key, "/a " + question, **kwargs))
        await loop._tick()
        return "\n".join(m.text for m in answers.calls[-1][1])

    first = await ask(
        "question",
        "whats this",
        reply_id="robot",
        reply_author=wa.identity.owner,
        quote={"file": file(b.data)},
    )
    second = await ask("confirm", "its video?")
    third = await ask("again", "is it a photo or a video?")
    for context in (second, third, first):
        assert "red jersey" in context
        assert f"File type: {kind}" in context
        assert "HR team" not in context
    assert len(vision.calls) == 1
    assert wa.sync.dialogue[-1].file_refs == ("robot",)
    changed = await ask("switch", "What did the HR team email say about the interview?")
    assert "HR team" in changed and "red jersey" not in changed
    # The original question and follow-ups no longer fit in the four-pair
    # prompt window. Only the authorized file description names the robot.
    for i in range(3):
        wa.sync.dialogue.append(Exchange(f"note{i}", f"ack{i}", f"New topic {i}", "All right"))
    answers.turns.append(Turn(text="The robot demonstration."))
    restored = await ask("return", "Back to that robot")
    assert "red jersey" in restored and "HR team" not in restored
    assert wa.sync.dialogue[-1].subject == "question"
    assert wa.sync.dialogue[-1].file_refs == ("robot",)
    assert len(vision.calls) == 1


@pytest.mark.parametrize("chat", [True], indirect=True)
@pytest.mark.parametrize("work_enabled", [False, True])
async def test_video_clarification_replay_and_return_after_reconnect(chat, db, work_enabled):
    from uuid import uuid4

    from test_native_tools import NativeKit
    from test_query_pipeline_loop import _pipeline
    from test_work import start

    from aether.llm.types import ToolCall, VideoBlock
    from aether.memory.access import at_revision
    from aether.scope import use_scope

    wa, bridge, kit, _ = chat
    loop = kit.loop
    loop._surfaces.messaging = wa.config.messaging
    if work_enabled:
        from aether.memory.access import LEGACY
        from aether.memory.storage import MemoryAccess
        from aether.memory.work import WorkStore

        loop.memory_access = MemoryAccess(db, wa.store.cipher)
        async with loop.memory_access.change(LEGACY.model_copy(update={"continuity": "local"})):
            pass
        loop._work = WorkStore(loop.memory_access, enabled=True)
        loop._focus = loop._work.focus
        with at_revision(1):
            await loop._work.change(
                uuid4(), start("Harbour"), home=loop._surfaces.endpoint(wa).work_key
            )
    loop._events, loop._media = wa.sync.events, wa.sync.media
    loop._query_pipeline = _pipeline((1, 1, "SWASTIK newsletter about students and a robot"))
    bridge.data = b"....ftypisom" + b"original"
    vision = FakeProvider(
        [
            Turn(
                text='{"description":"A student shows a robot at the fair", "speech_status":"audible"}'
            ),
            Turn(text="The boy says Ready now at 00:03."),
        ]
    )
    models = FakeRegistry(vision)
    loop._attachments = AttachmentProcessor(models, loop._events, media=loop._media)
    tools = NativeKit(
        events=loop._events,
        media=loop._media,
        providers=models,
        surfaces=loop._surfaces,
        work=loop._work,
    )
    loop._tools = tools.registry
    answers = FakeProvider([])
    loop._providers = FakeRegistry(answers)

    async def ask(key, text, reply, **kwargs):
        answers.turns.append(Turn(text=reply))
        await wa.sync.receive(wa.access, incoming(wa, key, "/a " + text, **kwargs))
        await loop._tick()
        return "\n".join(m.text for m in answers.calls[-1][1])

    first = await ask(
        "q",
        "can u check this out",
        "A robot demonstration.",
        reply_id="clip",
        reply_author=wa.identity.owner,
        quote={"file": file(bridge.data)},
    )
    mid = await loop._media._pool.fetchval("SELECT id FROM media_blobs")
    assert "Harbour" not in first
    assert f"media id {mid}" in first
    assert "not a transcript" in vision.calls[0][0]
    for key, text in [
        ("follow", "his last statement?"),
        ("clarify", "the boy in video"),
        ("related", "related robot?"),
        ("again", "do we had any video of robot and students"),
    ]:
        if key == "clarify":
            answers.turns.append(
                Turn(
                    tool_calls=[
                        ToolCall(
                            "check",
                            "media__view",
                            {
                                "media_id": mid,
                                "question": "What did the boy say last?",
                                "_plain": "Checking the speaker.",
                            },
                        )
                    ]
                )
            )
        context = await ask(key, text, "Which speaker?" if key == "follow" else "Ready now.")
        system, _, offered = answers.calls[-1]
        ready, _, deferred = system.partition("Tools available but not loaded yet")
        assert "media__view —" in ready and "media__view —" not in deferred
        assert any(tool.name == "media__view" for tool in offered)
        assert "Harbour" not in context
        assert "robot at the fair" in context and "SWASTIK" not in context
        assert wa.sync.dialogue[-1].file_refs == ("clip",)
        assert wa.sync.dialogue[-1].subject == "q"
    assert "his last statement?" in context
    assert len(vision.calls) == 2
    assert "boy" in vision.calls[1][1][0].text
    block = next(b for b in vision.calls[1][1][0].blocks if isinstance(b, VideoBlock))
    assert base64.b64decode(block.data_b64) == bridge.data
    changed = await ask("new", "do we had any discussion of ind vs sri", "A match.")
    assert "robot at the fair" not in changed
    returned = await ask("return", "about any robot and students video?", "A robot.")
    assert "robot at the fair" in returned and "SWASTIK" not in returned
    before = loop._surfaces.handoff_endpoints()["whatsapp"]
    await wa.stop()
    await wa.resume_link()
    after = loop._surfaces.handoff_endpoints()["whatsapp"]
    assert before[0].work_key and before[0].work_key == after[0].work_key
    assert before[1] != after[1]
    if work_enabled:
        work = await ask("project", "Where did we leave Harbour?", "Review Harbour.")
        assert "Review Harbour" in work and "robot at the fair" not in work
    await wa.sync.receive(wa.access, incoming(wa, "return-file", "/a send me the original"))
    origin = loop._message_origin(loop._queue.get_nowait())

    with (
        use_scope(loop._surfaces.endpoint(wa)),
        use_origin(origin),
        at_revision(1 if work_enabled else None),
    ):
        found = await tools.run("find_media", {"match": "robot fair", "kind": "video"})
        assert f"media id {mid}" in found
        result = await tools.run("share_media", {"media_id": mid, "text": "Here it is."})
    assert bridge.data_file == bridge.data, result


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_reviewed_whatsapp_handoff_expires_on_reconnect(chat, db):
    from uuid import uuid4

    from test_work import change, start

    from aether.memory.access import LEGACY
    from aether.memory.storage import MemoryAccess
    from aether.memory.work import WorkStore

    wa, bridge, kit, _ = chat
    loop = kit.loop
    loop._surfaces.messaging = wa.config.messaging
    loop.memory_access = MemoryAccess(db, wa.store.cipher)
    async with loop.memory_access.change(LEGACY.model_copy(update={"continuity": "handoff"})):
        pass
    store = loop._work = WorkStore(
        loop.memory_access, enabled=True, endpoints=loop._surfaces.handoff_endpoints
    )
    key = uuid4()
    await store.change(key, start("Exhibition"))
    preview = await store.change(key, change("preview_handoff", 1, endpoint="whatsapp"))
    await store.change(key, change("handoff", 1, endpoint="whatsapp", review=preview["review"]))
    command = (await store.inspect(key=key))["items"][0]["handoff"]["command"]
    if wa.identity.owner == ACCOUNT:
        command = "/a " + command

    async def ask(mid):
        await wa.sync.receive(wa.access, incoming(wa, mid, command))
        await loop._tick()
        assert not wa.sync.dialogue and not kit.connector.sent
        return bridge.sent[-1].text

    assert "Review Exhibition" in await ask("opened")
    await wa.stop()
    await wa.resume_link()
    assert "unavailable" in await ask("expired")


@pytest.mark.parametrize("chat", [True], indirect=True)
async def test_video_detail_cannot_switch_to_another_stored_clip_or_search(chat, db):
    from test_native_tools import NativeKit

    from aether.llm.types import ToolCall, VideoBlock

    wa, bridge, kit, _ = chat
    loop = kit.loop
    loop._events, loop._media = wa.sync.events, wa.sync.media
    vision = FakeProvider(
        [
            Turn(text="A place on a map"),
            Turn(text="A motorcycle"),
            Turn(text="No signs visible"),
            Turn(text="No clear words"),
        ]
    )
    models = FakeRegistry(vision)
    loop._attachments = AttachmentProcessor(models, loop._events, media=loop._media)
    loop._tools = NativeKit(
        events=loop._events, media=loop._media, providers=models, surfaces=loop._surfaces
    ).registry
    answers = FakeProvider([Turn(text="A map"), Turn(text="A motorcycle")])
    loop._providers = FakeRegistry(answers)
    for key, text in [("first", "what place is this?"), ("current", "I mean it")]:
        bridge.data = b"....ftypisom" + key.encode()
        await wa.sync.receive(
            wa.access,
            incoming(
                wa,
                key,
                "/a " + text,
                reply_id=key + "-clip",
                reply_author=wa.identity.owner,
                quote={"file": file(bridge.data, filename=key + ".mp4", media_type="video/mp4")},
            ),
        )
        await loop._tick()
    old, current = await db.fetchrow("SELECT min(id), max(id) FROM media_blobs")
    assert old != current

    def inspect(key, mid, text):
        return Turn(
            tool_calls=[
                ToolCall(
                    key,
                    "media__view",
                    {"media_id": mid, "question": text, "_plain": "Checking the video."},
                )
            ]
        )

    answers.calls.clear()
    answers.turns.append(inspect("wrong", old, "Where is it?"))
    for key, text in [("place", "what's place it is?"), ("words", "what's his last words")]:
        answers.turns.extend([inspect(key, current, text), Turn(text="I couldn't verify that.")])
        await wa.sync.receive(wa.access, incoming(wa, key, "/a " + text))
        await loop._tick()
        assert wa.sync.dialogue[-1].file_refs == ("current-clip",)
    assert len(vision.calls) == 4
    for _, messages, _ in vision.calls[2:]:
        block = next(b for b in messages[0].blocks if isinstance(b, VideoBlock))
        assert base64.b64decode(block.data_b64) == bridge.data
    for _, _, offered in answers.calls:
        assert {spec.name for spec in offered} == {"media__view", "message__ask", "message__send"}


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_list_followup_keeps_filter_across_a_quoted_clarification(chat):
    from aether.llm.types import ToolCall

    wa, bridge, kit, _ = chat
    loop = kit.loop
    listing = "1. Willow\n2. Horizon\n3. Amber\n4. Mercury\n5. Elm"
    question = "anything fake except those"
    loop._planner = FakeProvider([Turn(text='{"choice":1,"local":false,"inspect":"none"}')])
    answers = FakeProvider(
        [
            Turn(text=listing),
            Turn(
                tool_calls=[
                    ToolCall(
                        "ask",
                        "message__ask",
                        {
                            "question": "Which items do you mean?",
                            "_plain": "Checking which items you mean.",
                        },
                    )
                ]
            ),
            Turn(text="I need to check other listings."),
        ]
    )
    loop._providers = FakeRegistry(answers)

    async def ask(key, text, **kwargs):
        prefix = "/a " if wa.identity.owner == ACCOUNT else ""
        await wa.sync.receive(wa.access, incoming(wa, key, prefix + text, **kwargs))
        await loop._tick()
        return "\n".join(m.text for m in answers.calls[-1][1])

    await ask("options", "Find active, genuine internships in my mail")
    ref = bridge.sent[-1].operation
    context = await ask("filter", question)
    assert listing in context and context.endswith(question)
    assert "Willow" in loop._planner.calls[-1][1][0].text
    assert wa.sync.dialogue[-1].clarification
    context = await ask("clarify", "these", reply_id=ref, reply_author=ACCOUNT)
    assert listing in context and question in context and context.endswith("these")
    assert wa.sync.dialogue[-1].subject == "options"
    assert len(loop._planner.calls) == 1


@pytest.mark.parametrize("chat", [True], indirect=True)
@pytest.mark.parametrize("restart", [False, True])
async def test_semantic_critique_opens_original_before_first_answer_and_changes_topics(
    chat, db, restart
):
    from test_native_tools import NativeKit

    from aether.llm.types import VideoBlock

    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db) if restart else kit.loop
    loop._events, loop._media = wa.sync.events, wa.sync.media
    vision = FakeProvider(
        [Turn(text="A demonstration."), Turn(text="The wheel stops before the turn.")]
    )
    models = FakeRegistry(vision)
    loop._attachments = AttachmentProcessor(models, loop._events, media=loop._media)
    loop._tools = NativeKit(
        events=loop._events, media=loop._media, providers=models, surfaces=loop._surfaces
    ).registry
    answers = FakeProvider(
        [Turn(text="A demo"), Turn(text="The wheel stops."), Turn(text="New topic")]
    )
    loop._providers = FakeRegistry(answers)
    loop._planner = FakeProvider(
        [
            Turn(text='{"choice":1,"local":true,"inspect":"detail"}'),
            Turn(text='{"choice":0,"local":false,"inspect":"none"}'),
        ]
    )
    bridge.data = b"....ftypisom" + b"demo" * 25

    async def ask(key, text, **kwargs):
        await wa.sync.receive(wa.access, incoming(wa, key, "/a " + text, **kwargs))
        await loop._tick()
        return "\n".join(m.text for m in answers.calls[-1][1])

    await ask(
        "q",
        "here",
        reply_id="clip",
        reply_author=wa.identity.owner,
        quote={"file": file(bridge.data, filename="demo.mp4", media_type="video/mp4")},
    )
    if restart:
        from aether.chat import ChatHistory
        from aether.memory.access import at_revision
        from aether.scope import use_scope

        await wa.stop()
        loop._transcript = ChatHistory(db, wa.store.cipher)
        await wa.resume_link()
        assert not wa.sync.dialogue
        with (
            at_revision(0),
            use_scope(
                loop._surfaces.endpoint(wa), AsyncMock(return_value=True), whatsapp_history=True
            ),
        ):
            saved = await loop._transcript.whatsapp_window()
            assert [turn["text"] for turn in saved] == ["here", ""]
            assert saved[-1]["file_refs"] == ("clip",)
        assert not await loop._transcript.recent()
        # Simulate a cold event cache; exact file restoration cannot depend on it.
        loop._events._index.remove(await db.fetchval("SELECT id FROM events"))
    context = await ask("critique", "what's wrong in it?")
    assert len(vision.calls) == 2
    assert "The wheel stops before the turn" in context and context.endswith("what's wrong in it?")
    assert wa.sync.dialogue[-1].file_refs == ("clip",)
    block = next(b for b in vision.calls[-1][1][0].blocks if isinstance(b, VideoBlock))
    assert base64.b64decode(block.data_b64) == bridge.data
    assert "what's wrong in it?" in vision.calls[-1][1][0].text
    assert "demo.mp4" not in await ask("later", "What did I get in my inbox?")
    assert not wa.sync.dialogue[-1].file_refs and len(vision.calls) == 2


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_implicit_list_reference_after_reconnect_is_scoped_and_not_a_command(chat, db):
    wa, _, kit, _ = chat
    loop = with_history(wa, kit, db)
    answers = FakeProvider(
        [
            Turn(text="1. Juniper\n2. Cedar"),
            Turn(text="I can check the rest."),
            Turn(text="New question."),
            Turn(text="No list."),
        ]
    )
    loop._providers = FakeRegistry(answers)
    planner = FakeProvider(
        [Turn(text='{"choice":1,"local":false}'), Turn(text='{"choice":0,"local":false}')]
    )
    loop._planner = planner

    async def ask(key, text):
        prefix = "/a " if wa.identity.owner == ACCOUNT else ""
        await wa.sync.receive(wa.access, incoming(wa, key, prefix + text))
        await loop._tick()
        return "\n".join(m.text for m in answers.calls[-1][1])

    await ask("first", "Which offers are still open?")
    ref = wa.sync.dialogue[-1].reply_id
    await wa.stop()
    await wa.resume_link()
    assert not wa.sync.dialogue
    context = await ask("exclude", "Ignore those and check the rest")
    assert "Juniper" in planner.calls[0][1][0].text and "2. Cedar" in context
    assert wa.sync.previous_reply(ref) is None
    assert wa.sync.dialogue[-1].subject == "first"
    assert "Juniper" not in await ask("new", "What time is it?")
    assert await wa.sync.delete(wa.sync.owner_history_token()) == 6
    assert "Juniper" not in await ask("after", "The second one?")
    assert len(planner.calls) == 2


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_direct_file_reconnect_and_archive_deletion(chat, db):
    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db)
    loop._events = wa.sync.events
    loop._attachments = AttachmentProcessor(
        FakeRegistry(FakeProvider([])), loop._events, media=wa.sync.media
    )
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""
    await wa.sync.receive(
        wa.access,
        incoming(wa, "file", prefix + "save", flags=["caption"], attachments=[file(bridge.data)]),
    )
    await loop._tick()
    assert "File saved" in bridge.sent[-1].text
    await wa.stop()
    await wa.resume_link()
    answers = FakeProvider([Turn(text="Yes"), Turn(text="No")])
    loop._providers = FakeRegistry(answers)
    loop._planner = FakeProvider([Turn(text='{"choice":1,"local":true}')])

    async def ask(key):
        await wa.sync.receive(wa.access, incoming(wa, key, prefix + "What does it contain?"))
        await loop._tick()
        return "\n".join(m.text for m in answers.calls[-1][1])

    assert bridge.data.decode() in await ask("next")
    assert wa.sync.dialogue[-1].file_refs == ("file",)
    assert await wa.sync.delete(wa.sync.owner_history_token()) == 2
    assert await wa.sync.media.total_bytes() == len(bridge.data)
    assert bridge.data.decode() not in await ask("later")


async def test_owner_quota_keeps_old_original_and_requote_repairs_text_only(chat, db):
    from aether.media.store import MediaStoreFull

    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db)
    loop._events = wa.sync.events
    media = wa.sync.media
    loop._attachments = AttachmentProcessor(
        FakeRegistry(FakeProvider([])), loop._events, media=media
    )
    loop._providers = FakeRegistry(FakeProvider([Turn(text="Read it.") for _ in range(3)]))

    async def quote(key, ref):
        await wa.sync.receive(
            wa.access,
            incoming(
                wa,
                key,
                "Read it",
                reply_id=ref,
                reply_author=wa.identity.owner,
                quote={"file": file(bridge.data)},
            ),
        )
        await loop._tick()
        return bridge.sent[-1].text

    await quote("q1", "original")
    mid = await db.fetchval("SELECT id FROM media_blobs")
    media._config.storage_quota_mb = 1
    with pytest.raises(MediaStoreFull):
        await media.put(b"x" * 1048576, filename="new", origin="telegram")
    media._config.storage_quota_mb = 0
    bridge.data = b"another text file"
    assert "storage limit" in await quote("q2", "another")
    assert await media.stored(mid)
    media._config.storage_quota_mb = 1
    assert "storage limit" not in await quote("q3", "another")
    assert await db.fetchval("SELECT count(*) FROM media_blobs") == 2
    assert await db.fetchval("SELECT count(*) FROM events") == 2
    assert all(e.payload.get("media_id") for e in loop._events._index.recent(2))


async def test_forget_shared_owner_upload_frees_only_last_copy_and_tombstones(chat, db):
    from aether.memory.control import MemoryControl
    from aether.memory.lexical import LexicalIndex

    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db)
    s = wa.sync
    loop._events = s.events
    loop._attachments = AttachmentProcessor(FakeRegistry(FakeProvider([])), s.events, media=s.media)
    for key in ("first", "second"):
        await s.receive(
            wa.access, incoming(wa, key, "save", flags=["caption"], attachments=[file(bridge.data)])
        )
        await loop._tick()
    control = MemoryControl(
        pool=db,
        cipher=wa.store.cipher,
        audit=AsyncMock(),
        events=s.events,
        index=s.events._index,
        lexical=LexicalIndex(hot_chunks=100),
    )
    first, second = s.events._index.recent(2)
    assert await s.media.total_bytes() == len(bridge.data)
    assert await db.fetchval("SELECT count(*) FROM chat_messages") == 2
    await control.forget_event(first.id)
    assert await db.fetchval("SELECT count(*) FROM chat_messages") == 1
    assert await s.media.total_bytes() == len(bridge.data)
    s.paused = True
    await control.forget_event(second.id)
    assert not await db.fetchval("SELECT count(*) FROM chat_messages")
    assert not s.paused and not s.dialogue and not await s.media.total_bytes()
    loop._providers = FakeRegistry(FakeProvider([]))
    await s.receive(
        wa.access,
        incoming(
            wa,
            "new",
            "check",
            reply_id="first",
            reply_author=wa.identity.owner,
            quote={"file": file(bridge.data)},
        ),
    )
    await loop._tick()
    assert not await s.media.total_bytes()


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_old_result_set_and_correction_survive_cold_start(chat, db):
    from aether.chat import ChatHistory
    from aether.llm.types import ToolCall

    wa, _, kit, _ = chat
    loop = with_history(wa, kit, db)
    answers = FakeProvider(
        [
            Turn(text="1. Maple\n2. Cypress"),
            Turn(
                tool_calls=[
                    ToolCall(
                        "a",
                        "message__send",
                        {
                            "text": "Noted.",
                            "discussion": {
                                "exclude": [2],
                                "correction": "only domestic",
                                "preference": "invented",
                            },
                        },
                    )
                ]
            ),
            *[Turn(text="Okay") for _ in range(12)],
            Turn(text="Maple"),
            Turn(text="No context"),
        ]
    )
    loop._providers = FakeRegistry(answers)
    loop._planner = FakeProvider(
        [
            Turn(text='{"choice":"current","local":true}'),
            *[Turn(text='{"choice":0,"local":false}') for _ in range(12)],
            Turn(text='{"choice":1,"local":true}'),
        ]
    )

    async def ask(key, text):
        prefix = "/a " if wa.identity.owner == ACCOUNT else ""
        await wa.sync.receive(wa.access, incoming(wa, key, prefix + text))
        await loop._tick()
        return "\n".join(m.text for m in answers.calls[-1][1])

    await ask("first", "Show timber suppliers")
    await ask("second", "Drop number two, only domestic")
    assert wa.sync.dialogue[-1].episode == {
        "from_list": "first",
        "exclude": [2],
        "correction": "only domestic",
    }
    for i in range(12):
        await ask("filler" + str(i), "Change of subject")
    await wa.stop()
    await wa.resume_link()
    loop._transcript = ChatHistory(db, wa.store.cipher)
    context = await ask("back", "Which timber suppliers are left?")
    assert (
        "Cypress" in context
        and "only domestic" in context
        and '"excluded_item_numbers": [2]' in context
    )
    assert "invented" not in context and "Change of subject" not in context
    assert await wa.sync.delete(wa.sync.owner_history_token()) > 0
    assert "Cypress" not in await ask("forgot", "Which timber suppliers are left?")


async def test_unread_quote_retries_only_the_bound_original(chat, db):
    from test_native_tools import NativeKit

    from aether.llm.types import VideoBlock

    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db)
    loop._events, loop._media = wa.sync.events, wa.sync.media
    vision = FakeProvider([Turn(text=""), Turn(text="An empty stage.")])
    models = FakeRegistry(vision)
    loop._attachments = AttachmentProcessor(models, loop._events, media=loop._media)
    loop._tools = NativeKit(
        events=loop._events, media=loop._media, providers=models, surfaces=loop._surfaces
    ).registry
    answer = FakeProvider([Turn(text="An empty stage.")])
    loop._providers = FakeRegistry(answer)
    loop._planner = FakeProvider([])
    bridge.data = b"....ftypisom" + b"example" * 25
    await wa.sync.receive(
        wa.access,
        incoming(
            wa,
            "check",
            "What is this?",
            reply_id="movie",
            reply_author=wa.identity.owner,
            quote={"file": file(bridge.data, filename="demo.mp4", media_type="video/mp4")},
        ),
    )
    await loop._tick()
    assert len(vision.calls) == 2
    block = next(b for b in vision.calls[1][1][0].blocks if isinstance(b, VideoBlock))
    assert base64.b64decode(block.data_b64) == bridge.data
    assert "An empty stage." in "\n".join(m.text for m in answer.calls[-1][1])


async def test_unresolved_restored_file_never_offers_unrelated_actions(chat, db):
    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db)
    loop._events, loop._media = wa.sync.events, wa.sync.media
    vision = FakeRegistry(FakeProvider([Turn(text="A stage.")]))
    loop._attachments = AttachmentProcessor(vision, loop._events, media=loop._media)
    answer = FakeProvider([Turn(text="A stage."), Turn(text="Do you mean the recording?")])
    loop._providers = FakeRegistry(answer)

    class Offline:
        async def complete(self, *args, **kwargs):
            raise TimeoutError

    loop._planner = Offline()
    bridge.data = b"....ftypisom" + b"example" * 25
    await wa.sync.receive(
        wa.access,
        incoming(
            wa,
            "check",
            "What is this?",
            reply_id="movie",
            reply_author=wa.identity.owner,
            quote={"file": file(bridge.data, filename="demo.mp4", media_type="video/mp4")},
        ),
    )
    await loop._tick()
    await wa.stop()
    await wa.resume_link()
    await wa.sync.receive(wa.access, incoming(wa, "next", "What is in the background?"))
    await loop._tick()
    assert len(answer.calls) == 2
    assert {spec.name for spec in answer.calls[-1][2]} == {"message__send", "message__ask"}


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_owner_caption_can_ask_about_file_but_cannot_run_actions(chat):
    wa, b, kit, writes = chat
    kit.loop._events = wa.sync.events
    provider = FakeProvider([Turn(text="The schedule says Friday.")])
    b.data = b"Schedule: Friday"
    kit.loop._providers = FakeRegistry(provider)
    kit.loop._attachments = AttachmentProcessor(
        kit.loop._providers, wa.sync.events, media=wa.sync.media
    )
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""
    await wa.sync.receive(
        wa.access,
        incoming(
            wa, "question", prefix + "When is it?", flags=["caption"], attachments=[file(b.data)]
        ),
    )
    await kit.loop._tick()
    assert not writes and len(provider.calls) == 1 and not provider.calls[0][2]
    assert "Friday" in b.sent[-1].text


async def test_personal_fact_from_saved_file_after_reconnect(chat):
    wa, bridge, kit, _ = chat
    loop = kit.loop
    loop._events = wa.sync.events
    answers = FakeProvider([Turn(text="ZX-056")])
    loop._providers = FakeRegistry(answers)
    loop._attachments = AttachmentProcessor(loop._providers, wa.sync.events, media=wa.sync.media)
    bridge.data = b"Member ID: ZX-056"
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""
    await wa.sync.receive(
        wa.access,
        incoming(wa, "upload", prefix + "save", flags=["caption"], attachments=[file(bridge.data)]),
    )
    await loop._tick()
    assert "File saved" in bridge.sent[-1].text
    await wa.stop()
    await wa.resume_link()
    loop._planner = FakeProvider(
        [
            Turn(
                text='{"context":"ordinary","destination":"conversation","lookup":true,"change":"","file_queries":["member id"]}'
            )
        ]
    )
    await wa.sync.receive(
        wa.access, incoming(wa, "later", prefix + "What is my membership identifier?")
    )
    await loop._tick()
    assert loop._planner.calls
    assert "Member ID: ZX-056" in answers.calls[-1][1][-1].text


@pytest.mark.parametrize("chat", [True, False], indirect=True)
async def test_private_owner_setup_in_whatsapp(chat, db):
    from test_introduction import result

    from aether.workspace import Workspace

    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db)
    ws = loop._workspace = Workspace(db, cipher=wa.store.cipher)
    await ws.ensure_scaffold()
    loop._planner = FakeProvider(
        [result("answer", full_name="Sam Rivera", name="Sam", focus="design", tone="short")]
    )
    prefix = "/a " if wa.identity.owner == ACCOUNT else ""
    for key, text in [
        ("begin", "/setup"),
        ("answers", "Sam Rivera, call me Sam, design, short"),
        ("edit", "/profile Full name: Sam Diaz"),
    ]:
        await wa.sync.receive(wa.access, incoming(wa, key, prefix + text))
        await loop._tick()
        if key == "begin":
            assert "full name" in bridge.sent[-1].text
        if key == "answers":
            assert "Full name: Sam Rivera" in {e.text for e in await ws.profile()}
    assert {e.text for e in await ws.profile()} == {
        "Name: Sam",
        "Full name: Sam Diaz",
        "Focus: design",
        "Tone: short",
    }
    assert not kit.connector.sent
    assert not await db.fetchval("SELECT count(*) FROM chat_messages")


async def test_find_then_view_owner_pdf_keeps_file_for_next_people(chat, db):
    from fakes import recorded_rounds
    from test_attachments import MINIMAL_PDF
    from test_native_tools import NativeKit

    from aether.llm.types import ToolCall

    wa, bridge, kit, _ = chat
    loop = kit.loop
    loop._events, loop._media = wa.sync.events, wa.sync.media
    models = FakeRegistry(FakeProvider([]))
    loop._attachments = AttachmentProcessor(models, loop._events, media=loop._media)
    loop._tools = NativeKit(
        events=loop._events, media=loop._media, providers=models, surfaces=loop._surfaces
    ).registry
    bridge.data = MINIMAL_PDF.replace(b"hello world", b"Jo 34 Li 52")
    await wa.sync.receive(
        wa.access,
        incoming(
            wa,
            "original",
            "save",
            flags=["caption"],
            attachments=[file(bridge.data, filename="list.pdf", media_type="application/pdf")],
        ),
    )
    await loop._tick()
    assert "File saved" in bridge.sent[-1].text
    mid = await db.fetchval("SELECT id FROM media_blobs")
    await wa.stop()
    await wa.resume_link()
    answers = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall("load", "tools__load", {"ids": ["media__find", "media__view"]})
                ]
            ),
            Turn(
                tool_calls=[
                    ToolCall(
                        "find",
                        "media__find",
                        {"match": "list.pdf", "_plain": "Finding the document."},
                    )
                ]
            ),
            Turn(
                tool_calls=[
                    ToolCall(
                        "open",
                        "media__view",
                        {
                            "media_id": mid,
                            "event_id": 9999,
                            "question": "Check Jo",
                            "_plain": "Reading the document.",
                        },
                    )
                ]
            ),
            Turn(text="Jo 34"),
            Turn(text="Li 52"),
        ]
    )
    loop._providers = FakeRegistry(answers)
    await wa.sync.receive(wa.access, incoming(wa, "lookup", "Find the roster I sent and check Jo"))
    await loop._tick()
    rounds = recorded_rounds(answers.calls[-1][1])
    assert rounds[-1][0]["status"] == "ok", rounds
    assert wa.sync.dialogue[-1].file_refs == ("original",)
    loop._planner = FakeProvider([Turn(text='{"choice":1,"local":true}')])
    await wa.sync.receive(wa.access, incoming(wa, "next", "and for Li?"))
    await loop._tick()
    assert "Li 52" in answers.calls[-1][1][-1].text
