"""Owner controls exercised through real panel routes, ingress and sealed stores."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fakes import FakeProvider
from test_agent_loop import LoopKit, _msg
from test_api_routes import _app, _client
from test_memory_control import _ingest, _world
from test_proactive_store import _claim
from test_proactive_worker import FakeCounters, FakeSkill, _config, _worker

from aether.authz.audit import AuditLog
from aether.chat.ws import ChatHistory
from aether.config import MediaConfig
from aether.connectors.attachments import AttachmentProcessor
from aether.connectors.base import Attachment
from aether.llm.types import Turn
from aether.media.store import MediaStore
from aether.memory.access import LEGACY, at_revision
from aether.memory.crypto import Cipher, CryptoError
from aether.memory.db import run_migrations
from aether.memory.deliveries import Deliveries
from aether.memory.inbound import DbInboundStates, inbound_key
from aether.memory.storage import MemoryAccess, schema_violations
from aether.memory.summaries import DAILY
from aether.proactive.store import ProactiveStore
from aether.scope import AccessChanged, RecallScope, use_scope

pytestmark = pytest.mark.integration
AUTH = {"x-aether-token": "secret"}


async def test_controls_upgrade_rotation_missing_row_and_conflict(db):
    migration = Path("src/aether/migrations/039_memory_access.sql").read_text()
    await db.execute("DROP TABLE memory_access")
    await db.execute(migration.split(";")[0])
    await db.execute(migration)
    await db.execute(Path("src/aether/migrations/044_attention.sql").read_text())
    upload_migration = Path("src/aether/migrations/049_upload_revision.sql").read_text()
    await db.execute(upload_migration)
    await db.execute(upload_migration)
    assert await db.fetchval("SELECT upload_revision IS NULL FROM memory_access WHERE id=1")
    assert await db.fetchval("SELECT attention_enc IS NULL FROM memory_access WHERE id=1")
    world = await _world(db)
    async with _client(_app(None, memory_control=world.control)) as client:
        url = "/api/memory/controls"
        assert (await client.get(url)).status_code == 401
        response = await client.get(url, headers=AUTH)
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert body["preferences"] == LEGACY.model_dump()
        body["preferences"]["private"] = True
        assert (await client.put(url, json=body)).status_code == 401
        changed = await client.put(url, json=body, headers=AUTH)
        assert changed.status_code == 200 and changed.json()["revision"] == 1
        assert (await client.put(url, json=body, headers=AUTH)).status_code == 409
        body["preferences"]["history"] = "false"
        assert (await client.put(url, json=body, headers=AUTH)).status_code == 422
        for path in ("items", "claims", "overview"):
            assert (await client.get("/api/memory/" + path, headers=AUTH)).headers[
                "cache-control"
            ] == "no-store"
        await db.execute(migration)
        assert not await run_migrations(db)
        assert not await schema_violations(db)
        row = await db.fetchrow("SELECT * FROM memory_access")
        assert row["key_version"] == "k1" and b"private" not in row["controls_enc"]
        await db.execute("UPDATE memory_access SET revision=revision+1")
        assert (await client.get(url, headers=AUTH)).status_code == 503
        await db.execute("DELETE FROM memory_access")
        assert (await client.get(url, headers=AUTH)).status_code == 503
        await db.execute(migration)
    old = MemoryAccess(db, Cipher(b"a" * 32))
    async with old.change(LEGACY.model_copy(update={"recent": False})):
        pass
    reader = MemoryAccess(db, Cipher(b"b" * 32, key_id="new", previous={"k1": b"a" * 32}))
    assert not (await reader.read())[1].recent
    with pytest.raises(CryptoError):
        await MemoryAccess(db, Cipher(b"c" * 32)).read()


def _chat(world, db, provider):
    access = world.control.access
    transcript = ChatHistory(db, access.cipher)
    kit = LoopKit(provider, transcript=transcript, attachments=AsyncMock())
    loop = kit.loop
    loop.memory_access = access
    loop._inbound_states = DbInboundStates(db, access.cipher)
    loop._surfaces.history = transcript
    loop._surfaces.attach_deliveries(Deliveries(db, access.cipher))
    return kit


async def test_private_mode_before_commands_attachments_and_timeout(db, caplog):
    world = await _world(db)
    access = world.control.access
    async with access.change(LEGACY.model_copy(update={"private": True})):
        pass
    provider = FakeProvider([Turn(text="private-output")])
    kit = _chat(world, db, provider)
    loop = kit.loop
    question = replace(
        _msg("/profile private-marker", reply_to_text="forbidden-quote"), message_id="one"
    )
    await loop.handle_inbound(question)
    await loop._tick()
    assert kit.connector.sent == ["private-output"]
    assert "private-marker" in repr(provider.calls) and "forbidden-quote" not in repr(
        provider.calls
    )
    assert provider.calls[0][2] == []
    await loop.handle_inbound(
        replace(
            question,
            message_id="two",
            attachments=(Attachment("doc", "private.txt", "text/plain", b"private-marker"),),
        )
    )
    await loop._tick()
    loop._attachments.process.assert_not_awaited()
    assert len(provider.calls) == 1
    provider.complete = AsyncMock(side_effect=TimeoutError("private-marker"))
    await loop.handle_inbound(replace(question, message_id="three"))
    await loop._tick()
    assert not loop._resumes and not kit.events.ingest_calls and not kit.traces.created
    assert "private-marker" not in caplog.text
    for table in (
        "events",
        "memory_chunks",
        "chat_messages",
        "summaries",
        "deliveries",
        "decision_traces",
        "focus",
        "media_blobs",
    ):
        assert not await db.fetchval(f"SELECT count(*) FROM {table}")
    assert await db.fetchval("SELECT count(*) FROM inbound_messages") == 3
    assert "private" not in repr(await loop._inbound_states.recent())
    async with access.change(LEGACY):
        pass
    fresh = FakeProvider([Turn(text="ordinary")])
    again = _chat(world, db, fresh)
    await again.loop.handle_inbound(question)
    await again.loop.handle_inbound(replace(_msg("Next question"), message_id="four"))
    await again.loop._tick()
    assert "private" not in repr(fresh.calls[0][1])
    assert again.connector.sent == ["ordinary"]


async def test_queued_request_and_inflight_answer_cannot_cross_revision(db):
    world = await _world(db)
    provider = FakeProvider([])
    kit = _chat(world, db, provider)
    access = world.control.access
    await kit.loop.handle_inbound(replace(_msg("queued-marker"), message_id="one"))
    await access.invalidate()
    await kit.loop._tick()
    assert not provider.calls and not kit.events.ingest_calls
    event_id = await _ingest(world)

    async def change(*args, **kwargs):
        with at_revision(None):
            await world.control.forget_event(event_id)
        return Turn(text="stale-marker")

    provider.complete = AsyncMock(side_effect=change)
    await kit.loop.handle_inbound(replace(_msg("another question"), message_id="two"))
    await kit.loop._tick()
    provider.complete.assert_awaited_once()
    assert not kit.connector.sent and not kit.loop._resumes
    assert "stale-marker" not in repr(kit.traces.created)
    assert not await db.fetchval("SELECT count(*) FROM deliveries")


async def test_forget_failure_is_atomic_and_late_summary_rejected(db):
    world = await _world(db)
    event_id = await _ingest(world)
    access = world.control.access
    old, _ = await access.read()
    with pytest.raises(RuntimeError):
        async with access.change() as conn:
            await conn.execute("DELETE FROM events WHERE id=$1", event_id)
            raise RuntimeError("interruption")
    assert await access.current(old) and await db.fetchval("SELECT 1 FROM events")
    async with access.change(
        LEGACY.model_copy(update={"history": False, "personalization": False})
    ):
        pass
    async with _client(_app(None, memory_control=world.control)) as client:
        target = {"kind": "event", "id": event_id}
        preview = await client.post("/api/memory/preview", headers=AUTH, json=target)
        assert (
            preview.headers["cache-control"] == "no-store"
            and "search entries" in preview.json()["plain"]
        )
        result = await client.post("/api/memory/forget", headers=AUTH, json=target)
        assert result.json()["forgot"] and result.headers["cache-control"] == "no-store"
    assert not await db.fetchval("SELECT 1 FROM events")
    assert await db.fetchval("SELECT 1 FROM forgotten_events")
    with at_revision(old), pytest.raises(AccessChanged):
        await world.summaries.upsert(DAILY, "yesterday", "stale-marker", [event_id])
    assert not await db.fetchval("SELECT 1 FROM summaries")


async def test_late_failure_cannot_restore_a_retry_after_forgetting(db):
    world = await _world(db)
    access = world.control.access
    deliveries = Deliveries(db, access.cipher)
    pending = await deliveries.record_queued("telegram", "held-marker")
    await access.invalidate()
    await deliveries.mark_failed(pending.id, "late failure")
    assert not await deliveries.undelivered()
    assert (await deliveries.get(pending.id)).status == "abandoned"
    await deliveries.mark_sent(pending.id, "receipt")
    assert (await deliveries.get(pending.id)).status == "sent"
    with at_revision(0), pytest.raises(AccessChanged):
        await deliveries.record_queued("telegram", "stale-marker")


async def test_disconnect_halts_connected_ingest_until_explicit_resume(db):
    world = await _world(db)
    access = world.control.access
    world.events.access = access
    await access.pause_sources()
    rev, prefs = await MemoryAccess(db, access.cipher).read()
    assert not prefs.connected
    params = {"source": "feed", "kind": "item", "payload": {"text": "source-marker"}}
    assert not (await world.events.ingest(**params)).stored
    async with access.change(LEGACY, expected=rev):
        pass
    with at_revision(rev):
        assert not (await world.events.ingest(**params)).stored
    assert (await world.events.ingest(**params)).stored


async def test_worker_recovery_rejects_stale_opportunity_before_planning(db):
    world = await _world(db)
    access = world.control.access
    world.events.access = access
    await access.invalidate()
    with at_revision(1):
        task = await _claim(
            ProactiveStore(db, access.cipher, AuditLog(db)),
            skill="followups",
            key="task",
            label="test",
            opportunity={},
            day="2026-12-21",
        )
    assert task.memory_revision == 1
    await access.invalidate()
    store = ProactiveStore(db, access.cipher, AuditLog(db))
    skill = FakeSkill()
    worker = _worker(store, FakeCounters(), _config(), [skill])
    worker._events = world.events
    assert await worker.cycle() == 0
    assert not skill.plan_calls and not skill.run_calls
    assert (await store.get(task.id)).status == "failed"
    assert "Access changed" in await worker.decide_task(task.id, "approve")


async def test_forget_targets_one_exchange_even_when_text_repeats(db):
    world = await _world(db)
    access = world.control.access
    history = ChatHistory(db, access.cipher)
    scope = RecallScope("telegram", "1", "test", "1", "1")
    ids = []
    with use_scope(scope):
        for exchange in ("first", "second"):
            result = await world.events.ingest(
                source="telegram",
                kind="chat_message",
                owner_chat=True,
                payload={"text": "same text", "chat_ref": "1"},
                dedup_key=inbound_key("telegram", "1", exchange, ""),
            )
            ids.append(result.event_id)
            await history.append("telegram", "in", "same text", exchange=exchange)
            if exchange == "first":
                await history.append("telegram", "out", "reply to forget", exchange=exchange)
        assert await world.control.forget_event(ids[0])
        rows = await history.recent(scoped=True)
        assert len(rows) == 1 and rows[0]["text"] == "same text"
        assert await world.events.get(ids[1])
        assert not await world.events.get(ids[0])
        assert await db.fetchval(
            "SELECT exchange_token FROM chat_messages"
        ) == access.cipher.blind_token("chat.exchange", scope.key + "second")


@pytest.mark.parametrize("choice", ["history", "personalization", "recent", "connected", "private"])
async def test_optional_context_can_be_narrowed_before_ingestion(db, choice):
    world = await _world(db)
    access = world.control.access
    provider = FakeProvider([Turn(text="OK")])
    kit = _chat(world, db, provider)
    with use_scope(RecallScope("telegram", "1", "test", "1", "1")):
        await ChatHistory(db, access.cipher).append(
            "telegram", "in", "prior-marker", exchange="old"
        )
    async with access.change(LEGACY.model_copy(update={choice: choice == "private"})):
        pass
    await kit.loop.handle_inbound(replace(_msg("current-marker"), message_id="current"))
    await kit.loop._tick()
    assert not kit.events.ingest_calls and not kit.traces.created
    assert len(provider.calls) == 1 and provider.calls[0][2] == []
    assert "current-marker" in repr(provider.calls[0][1])
    assert ("prior-marker" in repr(provider.calls[0][1])) == (choice not in {"recent", "private"})
    assert await db.fetchval("SELECT count(*) FROM chat_messages") == 1


async def test_quotes_after_access_change_require_retained_content_in_same_chat(db):
    world = await _world(db)
    access = world.control.access
    provider = FakeProvider([Turn(text="A draft"), Turn(text="A note")])
    kit = _chat(world, db, provider)
    loop = kit.loop
    media = MediaStore(db, access.cipher, MediaConfig())
    loop._attachments = AttachmentProcessor(loop._providers, kit.events, media=media)
    async with access.change(LEGACY.model_copy(update={"private": True})):
        pass
    async with access.change(LEGACY):
        pass
    scope = loop._bind(_msg("check")).scope
    with use_scope(scope):
        await loop._transcript.append("telegram", "in", "original draft", exchange="123")
        await media.put(b"blue orchid", filename="rules.txt", origin="telegram")
    for key, attachment in [("a", None), ("b", b"blue orchid"), ("c", b"secret")]:
        await loop.handle_inbound(
            replace(
                _msg("follow this", reply_to_id="123", reply_to_text="old transport text"),
                message_id=key,
                reply_file=Attachment("doc", "new.txt", "text/plain", attachment)
                if attachment
                else None,
            )
        )
        await loop._tick()
    assert len(provider.calls) == 2
    assert "original draft" in provider.calls[0][1][-1].text
    assert "blue orchid" in provider.calls[1][1][-1].text
    assert "old transport text" not in repr(provider.calls)
    assert "resend" in kit.connector.sent[-1]
