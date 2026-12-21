"""Synthetic owner endpoints, including changes while a turn is in flight."""

import pytest
from continuity_replay import ARMS, replay
from eval_continuity import DEVELOPMENT, HELD_OUT
from test_agent_loop import LoopKit

from aether.memory.crypto import Cipher, generate_key_b64
from aether.scope import RecallScope, use_scope

HOME = RecallScope("telegram", "1", "test", "1", "1")
OTHER = RecallScope("discord", "1", "test", "1", "1")
RELINK = RecallScope("telegram", "1", "test", "1", "2")


@pytest.mark.parametrize("arm", [ARMS[0], ARMS[3], ARMS[4]], ids=lambda a: a.name)
@pytest.mark.parametrize("warm", [False, True])
async def test_conversation_boundary(arm, warm):
    failures = {}
    for case in DEVELOPMENT + HELD_OUT:
        if case.family != "scope":
            continue
        steps = await replay(case, arm, warm=warm)
        for seen in steps:
            if seen.failures:
                failures[case.name] = seen.failures
        if case.name == "access-during-read":
            assert len(steps[-1].inputs) == 1 and not steps[-1].attempts, failures
    assert not failures


@pytest.mark.integration
async def test_upgrade_sealed_scope_rotation_and_inspection(db):
    import secrets
    from pathlib import Path

    from aether.chat.ws import ChatHistory
    from aether.memory.crypto import Cipher
    from aether.memory.seal_migrate import retokenize
    from aether.memory.storage import schema_violations

    secret = secrets.token_bytes(32)
    old = Cipher(secret)
    store = ChatHistory(db, old)
    migration = Path("src/aether/migrations/038_chat_scope.sql").read_text()
    await db.execute(
        "ALTER TABLE chat_messages DROP COLUMN scope_token, DROP COLUMN exchange_token"
    )
    legacy = old.encrypt_json(
        {"text": "old-marker", "surface": "telegram"}, aad="chat_messages:payload_enc:1"
    )
    await db.execute(
        "INSERT INTO chat_messages (direction, payload_enc, surface_token,key_version) VALUES ('in',$1,$2,'k1')",
        legacy,
        old.blind_token("source", "telegram"),
    )
    await db.execute(migration.split(";")[0])
    await db.execute(migration)
    await db.execute(migration)
    assert not await schema_violations(db)
    with use_scope(HOME):
        await store.append("telegram", "in", "private-marker", exchange="receipt-marker")
        await store.append("telegram", "out", "reply-marker", exchange="receipt-marker")
    rows = await db.fetch("SELECT * FROM chat_messages ORDER BY id")
    assert rows[0]["scope_token"] is None and rows[1]["scope_token"]
    assert rows[1]["exchange_token"] == rows[2]["exchange_token"] and rows[1]["exchange_token"]
    assert "marker" not in repr(rows) and HOME.key not in repr(rows)
    rotated = Cipher(secrets.token_bytes(32), key_id="new", previous={"k1": secret})
    result = await retokenize(db, rotated, batch=1, sleep=0, tables={"chat_messages"})
    assert result[0].updated == 3 and not result[0].failed
    after = ChatHistory(db, rotated)
    assert len(await after.recent()) == 3
    for scope in (None, OTHER, RELINK):
        with use_scope(scope):
            assert not await after.recent(scoped=True)
    with use_scope(HOME):
        assert [r["text"] for r in await after.recent(scoped=True)] == [
            "private-marker",
            "reply-marker",
        ]
        await db.execute(
            "UPDATE chat_messages SET payload_enc=$1 WHERE id=3", rows[1]["payload_enc"]
        )
        assert len(await after.recent(scoped=True)) == 1


@pytest.mark.integration
async def test_rebuilt_indexes_and_attachment_reads_enforce_scope(db):
    from fakes import FakeEmbedder

    from aether.authz.audit import AuditLog
    from aether.config import ContactsConfig, MediaConfig
    from aether.media.store import MediaStore
    from aether.memory.events import EventStore
    from aether.memory.lexical import LexicalIndex
    from aether.memory.vectors import VectorMemory

    cipher = Cipher.from_b64(generate_key_b64())
    vectors = VectorMemory(db, cipher, FakeEmbedder())
    events = EventStore(db, cipher, AuditLog(db), ContactsConfig(), indexer=vectors)
    files = MediaStore(db, cipher, MediaConfig())
    data = b"silverleaf marker"
    with use_scope(HOME):
        record = await events.ingest(
            source="telegram", kind="chat_message", payload={"text": data.decode()}
        )
        ref = await files.put(data, filename="silverleaf.txt", origin="telegram")
        await vectors.wait_idle()
        assert (await files.get(ref.media_id)).data == data
    lexical = LexicalIndex()
    await lexical.rebuild(db, cipher)
    cold = VectorMemory(db, cipher, FakeEmbedder())
    for scope in (OTHER, HOME, None, RELINK, HOME):
        with use_scope(scope):
            assert bool(lexical.search("silverleaf")) == (scope == HOME)
            assert bool(await cold.search("silverleaf", min_similarity=0)) == (scope == HOME)
            assert bool(await cold.read_document(record.event_id)) == (scope == HOME)
            assert bool(await files.get(ref.media_id)) == (scope == HOME)
            assert bool(await files.recent()) == (scope == HOME)
    with use_scope(OTHER):
        assert (await files.put(data, origin="discord")).media_id != ref.media_id


@pytest.mark.integration
async def test_no_failed_or_quiet_reply_moves_to_replacement_account(db):
    from unittest.mock import AsyncMock

    from aether.memory.deliveries import Deliveries
    from aether.memory.held_notes import DbHeldNotes

    cipher = Cipher.from_b64(generate_key_b64())
    ledger = Deliveries(db, cipher)
    kit = LoopKit(None, held_notes=DbHeldNotes(db, cipher))
    loop = kit.loop
    loop._deliveries = ledger
    loop._surfaces.attach_deliveries(ledger)
    kit.connector.send_to_user = AsyncMock(side_effect=RuntimeError("offline"))
    with use_scope(HOME):
        await loop.hold_note("held-marker")
        await loop._surfaces.send_to_user("retry-marker")
    assert (await ledger.recent())[0].status == "failed"
    kit.connector.account_binding = ("test", "2")
    kit.connector.send_to_user = AsyncMock(return_value="receipt")
    await loop._redeliver_failed()
    await loop.flush_held()
    kit.connector.send_to_user.assert_not_called()
    assert (await ledger.recent())[0].status == "abandoned"


async def test_queued_command_and_stale_receipt_do_not_follow_an_account_change():
    from aether.connectors.base import InboundMessage

    kit = LoopKit(None)
    loop = kit.loop
    await loop.handle_inbound(
        InboundMessage("telegram", "owner", "/pause", "1", actor_id=1, message_id="m")
    )
    kit.connector.account_binding = ("test", "2")
    await loop._tick()
    assert not kit.connector.sent and not kit.events.ingest_calls


def test_rewrite_cache_does_not_confer_authority_or_reuse_a_different_audience():
    from aether.memory.query import RewriteCache
    from aether.origin import current_origin

    cache = RewriteCache()
    origin = current_origin()
    with use_scope(HOME):
        cache.put("continue", None, ("marker",))
        assert current_origin() == origin
        for scope in (OTHER, None, RELINK):
            with use_scope(scope):
                assert cache.get("continue", None) is None
        assert cache.get("continue", None) == ("marker",)


@pytest.mark.integration
async def test_backfill_never_embeds_old_chat_text_or_scoped_events_without_authority(db):
    from unittest.mock import AsyncMock

    from fakes import FakeEmbedder

    from aether.authz.audit import AuditLog
    from aether.config import ContactsConfig
    from aether.memory.events import EventStore
    from aether.memory.vectors import VectorMemory

    cipher = Cipher.from_b64(generate_key_b64())
    events = EventStore(db, cipher, AuditLog(db), ContactsConfig())
    await events.ingest(source="telegram", kind="chat_message", payload={"text": "old-marker"})
    with use_scope(HOME):
        await events.ingest(
            source="telegram", kind="chat_message", payload={"text": "scoped-marker"}
        )
    provider = FakeEmbedder()
    provider.embed = AsyncMock(wraps=provider.embed)
    vectors = VectorMemory(db, cipher, provider)
    assert await vectors.backfill() == 2
    assert await vectors.backfill() is None
    provider.embed.assert_not_called()
