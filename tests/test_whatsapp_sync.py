"""Offline conversation, scope, crash recovery and bounded media tests."""

import asyncio
import base64
import hashlib
import secrets
import time
from unittest.mock import AsyncMock

import pytest
from e2e.dev_server import PairBridge

from aether.config import AppConfig
from aether.connectors.attachments import MAX_CONTACT_BYTES, AttachmentProcessor
from aether.connectors.whatsapp import WhatsAppConnector
from aether.connectors.whatsapp.protocol import (
    Attachment,
    Binding,
    Change,
    Fetch,
    Frame,
    Idle,
    Message,
    Page,
    Poll,
    Save,
    Status,
    Transfer,
)
from aether.connectors.whatsapp.store import StaleSession
from aether.media.store import MediaStore, MediaStoreFull
from aether.memory.crypto import Cipher
from aether.memory.events import EventStore
from aether.memory.indexes import MemoryIndex
from aether.memory.storage import enforce_schema

pytestmark = pytest.mark.integration
ACCOUNT = PairBridge.account
CHAT = "12025550102@s.whatsapp.net"


def message(key="one", **kwargs):
    return Message.model_validate(
        {
            "account": ACCOUNT,
            "chat": CHAT,
            "chat_type": "direct",
            "author": CHAT,
            "direction": "incoming",
            "origin": "history",
            "timestamp": int(time.time()),
            "device": "external",
            "message_id": key,
            "body": "urgent synthetic comet",
            "flags": [],
            "reply_id": None,
            "attachments": [],
            **kwargs,
        }
    )


def file(data, **kwargs):
    return Attachment.model_validate(
        {
            "filename": "../../sample.txt",
            "ref": "opaque",
            "media_type": "image/jpeg",
            "digest": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            **kwargs,
        }
    )


class Bridge(PairBridge):
    def __init__(self):
        self.data = b"synthetic transcript"
        self.fetches = []
        self.inbox = []
        self.sync = False
        self.live = True

    async def exchange(self, frame):
        q = frame.payload
        if isinstance(q, Fetch):
            self.fetches.append(q.offset)
            chunk = self.data[q.offset : q.offset + 262144]
            data = Transfer(
                account=q.account,
                chat_type=q.chat_type,
                chat=q.chat,
                kind="media",
                ref=q.ref,
                chunk=base64.b64encode(chunk).decode(),
                byte_count=len(chunk),
                end=q.offset + len(chunk) == len(self.data),
            )
        elif isinstance(q, Poll):
            data = self.inbox.pop(0) if self.inbox else Idle()
        elif q.kind == "scope" and self.sync:
            data = Status(
                state="ready" if self.live else "syncing", account=q.account, capabilities=["chat"]
            )
        elif q.kind == "older":
            data = Idle(gap=True)
        else:
            reply = await super().exchange(frame)
            if self.sync and q.kind == "start":
                reply.payload.capabilities.append("chat")
            return reply
        return Frame.decode(frame.model_copy(update={"payload": data}).encode())


@pytest.fixture
async def link(db):
    c = AppConfig()
    c.messaging.whatsapp.enabled = True
    c.messaging.whatsapp.mode = "dedicated"
    cipher = Cipher(secrets.token_bytes(32))
    bridge = Bridge()
    wa = WhatsAppConnector(c, db, cipher, transport=lambda: bridge)
    events = EventStore(
        db,
        cipher,
        None,
        c.contacts,
        index=MemoryIndex(),
        indexer=AsyncMock(),
        enricher=AsyncMock(),
        enrichment=True,
    )
    events.attach_proactive(AsyncMock())
    wa.attach_memory(events, MediaStore(db, cipher, c.media), owner=AsyncMock())
    await wa.store.bind(
        Binding(
            account=ACCOUNT,
            mode="dedicated",
            confirmed=True,
            owner=bridge.owner,
            destination=bridge.owner,
            permission=1,
            mapping_revision=0,
        ),
        "synthetic",
    )
    await wa.resume_link()
    try:
        assert wa.access
        yield wa, bridge, wa.sync
    finally:
        await wa.stop()


@pytest.mark.parametrize("indexed", [True, False])
async def test_replay_edit_and_scope(link, db, indexed, monkeypatch):
    wa, b, s = link
    if not indexed:
        s.events._index = None
    a = wa.access
    old = message(body="/a urgent comet", timestamp=100)
    page = Page(
        account=ACCOUNT,
        chat=CHAT,
        chat_type="direct",
        messages=[old, message("approve", body="Approve", reply_id="old")],
        cursor="older",
        more=True,
    )
    with monkeypatch.context() as m:
        m.setattr(wa.store, "save_progress", AsyncMock(side_effect=ConnectionError))
        with pytest.raises(ConnectionError):
            await s.page(a, page)
    assert not await wa.store.progress(a.generation, CHAT)
    await s.page(a, page)
    assert (await wa.store.progress(a.generation, CHAT)).continuation == "older"
    (hit,) = await s.search("comet")
    assert hit.occurred_at.timestamp() == 100 and not hit.urgency and hit.meta["imported"]
    assert not (await s.receive(a, message(origin="live"))).stored
    assert not (
        await s.events.ingest(source="whatsapp", kind="message", payload={}, owner_chat=True)
    ).stored
    await s.receive(a, message("live", origin="live", body="meteor"))
    assert [e.meta["imported"] for e in await s.events.list_since(0)] == [True, True, False]
    assert not await s.events.recent()
    assert not await MemoryIndex().rebuild(db, s.cipher)
    s.events._indexer.index_event.assert_not_called()
    s.events._enricher.enrich.assert_not_called()
    assert not s.events._enriching and not s.owner.called
    await s.receive(a, message(edited_at=30, body="updated"))
    await s.receive(a, message(edited_at=20, body="stale"))
    assert not await s.search("comet") and (await s.search("updated"))[0].id == hit.id
    await s.receive(a, message(flags=["revoked"]))
    await s.page(a, page)
    assert not await s.events.get(hit.id)
    assert not await enforce_schema(db, "enforce")
    raw = str(await db.fetch("SELECT * FROM events"))
    assert "meteor" not in raw and CHAT not in raw
    wa.invalidate()
    assert not await s.search("meteor")
    with pytest.raises(StaleSession):
        await s.receive(a, old)
    await wa.refresh_scope()
    assert await s.search("meteor")
    await wa.disconnect()
    assert not await s.search("meteor")
    (item,) = await s.history()
    assert item["count"] == 2 and await s.delete(item["id"]) == 2
    assert not await s.history()


async def test_routing(link):
    wa, b, s = link
    a = wa.access
    for i, extra in enumerate(
        [
            {"account": CHAT},
            {"author": b.owner},
            {"chat_type": "group"},
            {"flags": ["echo"]},
            {"direction": "outgoing"},
            {"chat": "4@lid"},
        ]
    ):
        await s.receive(a, message(str(i), origin="live", **extra))
    assert not await s.history()
    for origin in ("history", "live"):
        await s.receive(a, message("old", chat=b.owner, author=b.owner, origin=origin))
    for flags in (["forwarded"], ["decision"], ["edited"], [], []):
        await s.receive(
            a, message(str(flags), chat=b.owner, author=b.owner, origin="live", flags=flags)
        )
    s.owner.assert_awaited_once()
    group = message(chat="111@g.us", chat_type="group", author=b.owner, origin="live")
    assert (await s.receive(a, group)).stored
    assert (
        await s.receive(a, message(author=ACCOUNT, direction="outgoing", device="primary"))
    ).stored
    assert s.owner.await_count == 1


async def pending(sync):
    return await anext(sync.rows(pending=True))


async def test_files_restart_dedup_and_deletion(link, db):
    wa, b, s = link
    for chat in [CHAT, b.owner]:
        await s.receive(wa.access, message(chat=chat, author=chat, attachments=[file(b.data)]))
    await wa.stop()
    b.sync = True
    await wa.resume_link()
    async with asyncio.timeout(5):
        while await db.fetchval("SELECT count(*) FROM whatsapp_messages WHERE pending"):
            await asyncio.sleep(0.01)
    first, second = await s.search("transcript")
    mid = first.payload["media_id"]
    assert first.payload["filename"] == "sample.txt" and second.payload["media_id"] == mid
    assert not await s.media.get(mid)
    assert not await s.media.recent()
    assert await s.delete(event_id=first.id) == 1
    assert not await s.media.get(mid, event_id=first.id)
    assert (await s.media.get(mid, event_id=second.id)).data == b.data
    await s.delete(event_id=second.id)
    assert not await s.media.total_bytes()
    assert len(b.fetches) == 2


async def test_stream_cap_and_false_lengths(link):
    wa, b, s = link
    for i, flags in enumerate([["view_once"], ["expired"], ["disappearing"]]):
        await s.receive(wa.access, message(str(i), flags=flags, attachments=[file(b.data)]))
    await s.receive(
        wa.access, message("large", attachments=[file(b.data, size=MAX_CONTACT_BYTES + 1)])
    )
    assert not b.fetches and not await anext(s.rows(pending=True), None)
    for i, size in enumerate([None, 1, None]):
        b.data = b"x" * (MAX_CONTACT_BYTES + (i != 2))
        await s.receive(
            wa.access, message("stream" + str(i), attachments=[file(b.data, size=size)])
        )
        row, _ = await pending(s)
        await s.download(wa.access, row)
        assert await s.media.total_bytes() == (MAX_CONTACT_BYTES if i == 2 else 0)


async def test_transfer_withdrawal_and_quota(link, monkeypatch):
    wa, b, s = link
    await s.receive(wa.access, message(attachments=[file(b.data)]))
    row, _ = await pending(s)
    exchange = b.exchange

    async def revoke(frame):
        response = await exchange(frame)
        wa.invalidate()
        return response

    with monkeypatch.context() as m:
        m.setattr(b, "exchange", revoke)
        with pytest.raises(StaleSession):
            await s.download(wa.access, row)
    assert not await s.media.total_bytes()
    await wa.refresh_scope()
    s.media._config.storage_quota_mb = 0
    with pytest.raises(MediaStoreFull):
        await s.download(wa.access, row)
    assert not await s.media.total_bytes()


async def test_selected_provider_and_history(link):
    wa, b, s = link
    providers = AsyncMock()
    model = AsyncMock()
    model.complete.return_value.text = "synthetic description"
    providers.for_role = lambda role: model if role == "image" else None
    s.processor = AttachmentProcessor(providers, s.events)
    b.data = b"\x89PNG\r\n\x1a\nsynthetic"
    for i, origin in enumerate(["history", "live", "live"]):
        if i == 2:
            model = AsyncMock()
            model.complete.return_value.text = "replacement"
        await s.receive(wa.access, message(str(i), origin=origin, attachments=[file(b.data)]))
        row, _ = await pending(s)
        await s.download(wa.access, row)
        assert model.complete.await_count == int(origin == "live")
    assert len(await s.search("replacement")) == 1


async def test_personal_scope_restart_and_panel(link, db):
    from test_api_routes import _app, _client

    from aether.config import ContactRule
    from aether.memory.vectors import VectorMemory

    wa, b, s = link
    await wa.disconnect()
    wa.config.messaging.whatsapp.mode = "personal"
    wa.config.contacts.whatsapp.mode = "enforce"

    async def pair(account):
        await wa.store.bind(
            Binding(
                account=account,
                owner=account,
                destination=account,
                mode="personal",
                permission=1,
                mapping_revision=0,
                confirmed=True,
            ),
            "synthetic",
        )
        b.account = account
        await wa.resume_link()

    await pair(ACCOUNT)
    a = wa.access
    assert not (await s.receive(a, message(attachments=[file(b.data)]))).stored
    for body in ("ordinary", "/aether request", "/ask", "/a request", "/a request"):
        await s.receive(
            a,
            message(
                body.replace(" ", "-"),
                chat=ACCOUNT,
                author=ACCOUNT,
                chat_type="self",
                device="primary",
                origin="live",
                direction="outgoing",
                body=body,
            ),
        )
    s.owner.assert_awaited_once()
    assert not await s.history() and not b.fetches
    wa.config.contacts.whatsapp.allowlist = [
        ContactRule(platform="whatsapp", handle="+12025550102")
    ]
    await wa.refresh_scope()
    wa.directory.aliases["+12025550102"].append("12@lid")
    assert (await s.receive(wa.access, message(author="12@lid", chat="12@lid"))).stored
    assert not (await s.receive(wa.access, message())).stored
    assert not (await s.receive(wa.access, message(chat="111@g.us", chat_type="group"))).stored
    await db.execute("UPDATE events SET indexed_at=NULL")
    assert await VectorMemory(db, s.cipher, AsyncMock()).backfill() is None
    wa.config.contacts.whatsapp.allowlist = []
    await wa.refresh_scope()
    assert not await s.search("comet")
    wa.config.contacts.whatsapp.mode = "off"
    await wa.refresh_scope()
    assert await s.search("comet")
    assert "Several WhatsApp contacts" in await s.recall({"query": "WhatsApp: Sam"})
    assert not await s.search("Sam")
    assert await s.search("+1 (202) 555-0102")
    await wa.disconnect()
    await pair("442025550100@s.whatsapp.net")
    assert not await s.search("comet")
    await wa.disconnect()
    await pair(ACCOUNT)
    assert await s.search("comet")
    await wa.disconnect()
    app = _app()
    app.state.whatsapp = wa
    async with _client(app) as client:
        client.headers["x-aether-token"] = "secret"
        url = "/api/whatsapp/history"
        response = await client.get(url)
        assert response.headers["cache-control"] == "no-store" and CHAT not in response.text
        (item,) = response.json()
        assert (await client.delete(url + "/" + item["id"])).json() == {"deleted": 1}
    await pair(ACCOUNT)
    assert (await s.receive(wa.access, message())).reason == "forgotten"


@pytest.mark.parametrize(
    "prefix,mime",
    [
        (b"OggS", "audio/ogg"),
        (b"....ftyp", "video/mp4"),
        (b"RIFF....WEBP", "image/webp"),
        (b"%PDF-", "application/pdf"),
    ],
)
async def test_file_types_and_bad_digest(link, prefix, mime):
    wa, b, s = link
    b.data = prefix + b"fixture"
    await s.receive(wa.access, message(attachments=[file(b.data)]))
    row, _ = await pending(s)
    await s.download(wa.access, row)
    assert (await s.read(row["id"])).payload["media_type"] == mime
    await s.receive(wa.access, message("bad", attachments=[file(b.data, digest="0" * 64)]))
    row, _ = await pending(s)
    await s.download(wa.access, row)
    assert (await s.read(row["id"])).payload["file"] == "Unavailable"
    assert not await anext(s.rows(pending=True), None)


async def test_live_enrichment_stays_scoped(link):
    from aether.memory.enrich import Enrichment

    wa, b, s = link
    s.events._enricher.enrich.return_value = Enrichment(summary="scoped summary", urgency=3)
    s.events._facts = AsyncMock()
    s.events._commitments = AsyncMock()
    await s.receive(wa.access, message(origin="live"))
    row, _ = await pending(s)
    await s.download(wa.access, row)
    assert (await s.search("scoped summary"))[0].urgency == 3
    assert not s.events._facts.mock_calls and not s.events._commitments.mock_calls
    assert not await s.events.recent_memorable()
    wa.invalidate()
    assert not await s.search("scoped summary")


async def test_lost_socket_flushes_and_restores_polling(link, monkeypatch):
    wa, b, s = link
    await wa.stop()
    b.sync = True
    b.inbox = [
        Status(state="reconnecting", account=ACCOUNT, capabilities=[], error="temporary"),
        message("after", origin="live", chat=b.owner, author=b.owner),
    ]
    commands = []
    exchange = b.exchange

    async def record(frame):
        commands.append(frame.payload.kind)
        if commands[-2:] == ["poll", "stop"] and not s.owner.called:
            update = Save(
                revision=frame.payload.revision,
                changes=[Change(namespace="session", ref="peer", value="updated")],
            )
            return frame.model_copy(update={"payload": update})
        return await exchange(frame)

    monkeypatch.setattr(b, "exchange", record)
    await wa.resume_link()
    async with asyncio.timeout(4):
        while not s.owner.called:
            await asyncio.sleep(0.01)
    first = commands.index("poll")
    assert commands[first : first + 4] == ["poll", "stop", "records", "start"]
    assert wa._lease.revision == 1
    assert wa.chat_ready and s.owner.await_args.args[0].message_id == "after"


async def test_new_contact_gap_and_control_during_import(link):
    wa, b, s = link
    await wa.stop()
    b.sync = True
    b.inbox = [
        Page(
            account=ACCOUNT,
            chat=CHAT,
            chat_type="direct",
            messages=[message(str(i)) for i in range(16)],
            cursor="next",
            more=True,
            request=True,
        ),
        message("command", origin="live", chat=b.owner, author=b.owner),
    ]
    await wa.resume_link()
    async with asyncio.timeout(4):
        while not s.gap or not s.owner.called:
            await asyncio.sleep(0.01)
    assert (await s.history())[0]["count"] == 16
    assert s.status == "Some earlier messages are unavailable."
    s.owner.assert_awaited_once()


async def test_rotated_tokens_and_stale_claim(link, db):
    from aether.connectors.whatsapp.store import SessionStore
    from aether.memory.seal_migrate import retokenize

    wa, b, s = link
    await wa.disconnect()
    old = secrets.token_bytes(32)
    wa.store = SessionStore(db, Cipher(old))
    binding = Binding(
        account=ACCOUNT,
        mode="dedicated",
        confirmed=True,
        owner=b.owner,
        destination=b.owner,
        permission=1,
        mapping_revision=0,
        challenge_id="enrollment",
    )
    await wa.store.bind(binding, "synthetic")

    def wire():
        cipher = wa.store.cipher
        wa.attach_memory(
            EventStore(db, cipher, None, wa.config.contacts),
            MediaStore(db, cipher, wa.config.media),
        )

    wire()
    await wa.resume_link()
    await wa.sync.receive(wa.access, message("enrollment", chat=b.owner, author=b.owner))
    assert not await wa.sync.history()
    await wa.sync.receive(wa.access, message("gone", flags=["revoked"]))
    await wa.sync.receive(wa.access, message(attachments=[file(b.data)]))
    row, _ = await pending(wa.sync)
    await wa.sync.download(wa.access, row)
    await wa.stop()
    rotated = Cipher(secrets.token_bytes(32), key_id="next", previous={"k1": old})
    jobs = await retokenize(
        db, rotated, tables={"whatsapp_keys", "whatsapp_sync", "events", "media_blobs"}
    )
    assert all(j.updated == 1 and not j.failed for j in jobs)
    wa.store = SessionStore(db, rotated)
    wire()
    await wa.resume_link()
    assert await wa.store.established(wa._lease.link_id, CHAT)
    assert (await wa.sync.receive(wa.access, message())).reason == "duplicate"
    assert (await wa.sync.receive(wa.access, message("gone"))).reason == "forgotten"
    assert len(await wa.sync.search("comet")) == 1
    await wa.store.revoke(wa.access.generation)
    assert not await wa.sync.search("comet")
    with pytest.raises(StaleSession):
        await wa.sync.receive(wa.access, message("late"))


async def test_budget_pauses_history_only(link):
    from aether.memory.budget import DailyBudget

    wa, b, s = link
    s.budget = DailyBudget(None, max_bytes=0, max_queries=0)
    assert s.defer_history()
    assert (await s.receive(wa.access, message("live", origin="live"))).stored
    assert "database" in s.status


async def test_stuck_live_start_reconnects_even_if_pings_succeed(link, monkeypatch, caplog):
    import aether.connectors.whatsapp as connector

    wa, b, _ = link
    await wa.stop()
    b.sync, b.live = True, False
    monkeypatch.setattr(connector, "PING_INTERVAL", 0.02)
    monkeypatch.setattr(connector, "LIVE_TIMEOUT", 0.08)
    await wa.resume_link()
    generation = wa.access.generation
    assert not wa.chat_ready and "Waiting for WhatsApp" in wa.summary()["progress"]
    b.live = True
    async with asyncio.timeout(4):
        while not wa.chat_ready:
            await asyncio.sleep(0.01)
    assert wa.access.generation > generation and wa.state == "ready"
    assert "did not finish starting live delivery" in caplog.text


async def test_contact_media_lookup_rechecks_chat(link):
    from types import SimpleNamespace

    from aether.memory.contact_files import ContactFiles
    from aether.origin import owner_message, use_origin
    from aether.scope import RecallScope, use_scope

    wa, b, s = link
    await s.receive(wa.access, message(attachments=[file(b.data)]))
    row, _ = await pending(s)
    await s.download(wa.access, row)
    event = await s.read(row["id"])
    reader = ContactFiles(s.events, s.media, SimpleNamespace(ready_connectors=[]))
    with use_scope(RecallScope("telegram", "1", "bot", "1", "v")), use_origin(owner_message()):
        params = {"event_id": event.id, "media_id": event.payload["media_id"]}
        assert await reader.find("comet", "", 1)
        assert (await reader.open(params)).data == b.data
        wa.invalidate()
        assert not await reader.open(params)


@pytest.mark.parametrize("download_first", [False, True])
async def test_caption_edit_preserves_original_and_unrelated_owner_dialogue(link, download_first):
    from aether.connectors.whatsapp.sync import Exchange

    wa, bridge, sync = link
    sync.dialogue.append(Exchange("a", "b", "question", "reply", file_refs=("clip",)))
    await sync.receive(wa.access, message(attachments=[file(bridge.data)]))
    if download_first:
        await sync.download(wa.access, (await pending(sync))[0])
    await sync.receive(wa.access, message(edited_at=50, body="corrected caption"))
    if not download_first:
        await sync.download(wa.access, (await pending(sync))[0])
    (event,) = await sync.search("corrected")
    mid = event.payload["media_id"]
    assert (await sync.media.get(mid, event_id=event.id)).data == bridge.data
    assert len(bridge.fetches) == 1
    assert sync.dialogue[-1].file_refs == ("clip",)
    sync.media._config.storage_quota_mb = 1
    with pytest.raises(MediaStoreFull):
        await sync.media.put(b"x" * 1048576, filename="new.txt", origin="telegram")
    assert (await sync.media.get(mid, event_id=event.id)).data == bridge.data
    await sync.receive(wa.access, message(flags=["revoked"]))
    assert not await sync.media.stored(mid)
    assert sync.dialogue[-1].file_refs == ("clip",)
