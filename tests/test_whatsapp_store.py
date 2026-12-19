"""Synthetic linked devices on disposable PostgreSQL only."""

import asyncio
import secrets

import asyncpg
import pytest

from aether.connectors.whatsapp.protocol import Binding, Change, Key, Load, Save
from aether.connectors.whatsapp.store import (
    DEVICE,
    Progress,
    RecoveryRequired,
    SessionStore,
    StaleSession,
)
from aether.memory.crypto import PURPOSE_WHATSAPP_DEVICE, Cipher
from aether.memory.seal_migrate import retokenize
from aether.memory.storage import enforce_schema

pytestmark = pytest.mark.integration


@pytest.fixture
def binding():
    return Binding(
        account="linked-account",
        owner="other-account",
        destination="other-account",
        mode="dedicated",
        permission=7,
        mapping_revision=2,
    )


def batch(value, revision=0):
    return Save(
        revision=revision,
        changes=[
            Change(namespace=ns, ref="same-address", value=value) for ns in ("identity", "session")
        ],
    )


async def test_round_trip_rotation_and_unlink(db, binding):
    key = secrets.token_bytes(32)
    store = SessionStore(db, Cipher(key))
    device = secrets.token_urlsafe()
    session = secrets.token_urlsafe()
    await store.bind(binding, device)
    with pytest.raises(asyncpg.UniqueViolationError):
        await store.bind(binding, device)
    with pytest.raises(RecoveryRequired):
        await store.claim("personal")
    lease = await store.claim("dedicated")
    gen = lease.generation
    assert (await store.keys(gen, batch(session))).revision == 1
    progress = Progress(
        chat="private-group",
        oldest="first",
        newest="last",
        continuation="cursor",
        pending_media=["file-ref"],
    )
    await store.save_progress(gen, progress)
    assert not await enforce_schema(db, "enforce")
    for table in ("whatsapp_links", "whatsapp_keys", "whatsapp_sync"):
        for row in await db.fetch(f"SELECT * FROM {table}"):
            raw = bytes(str(dict(row)), "utf8")
            assert not any(
                v.encode() in raw
                for v in (
                    device,
                    session,
                    binding.account,
                    binding.owner,
                    progress.chat,
                    "same-address",
                    "cursor",
                )
            )
            if table == "whatsapp_keys":
                assert PURPOSE_WHATSAPP_DEVICE.encode() in row["record_enc"]
    await store.release(gen)
    rotated = Cipher(secrets.token_bytes(32), key_id="next", previous={"k1": key})
    store = SessionStore(db, rotated)
    with pytest.raises(RecoveryRequired):
        await store.claim("dedicated")
    results = await retokenize(db, rotated, tables={"whatsapp_keys", "whatsapp_sync"}, batch=1)
    assert [(r.updated, r.failed) for r in results] == [(3, 0), (1, 0)]
    restored = await store.claim("dedicated")
    assert restored.binding == binding and restored.revision == 1 and restored.generation > gen
    current = restored.generation
    assert await store.progress(current, progress.chat) == progress
    assert (await store.keys(current, Load(revision=1, key=DEVICE))).value == device
    lookup = Key(namespace="session", ref="same-address")
    assert (await store.keys(current, Load(revision=1, key=lookup))).value == session
    await store.keys(current, batch(None, 1))
    assert (await store.keys(current, Load(revision=2, key=lookup))).value is None
    await store.revoke(current)
    with pytest.raises(StaleSession):
        await store.keys(current, batch(session, 2))
    await store.purge(current)
    for table in ("whatsapp_links", "whatsapp_keys", "whatsapp_sync"):
        assert await db.fetchval(f"SELECT count(*) FROM {table}") == 0
    await store.bind(binding, device)
    assert (await store.claim("dedicated")).generation > current
    with pytest.raises(StaleSession):
        await store.keys(current, batch(session))


async def test_competing_workers_revision_and_lease_expiry(db, binding):
    store = SessionStore(db, Cipher(secrets.token_bytes(32)))
    await store.bind(binding, secrets.token_urlsafe())
    results = await asyncio.gather(
        store.claim("dedicated"), store.claim("dedicated"), return_exceptions=True
    )
    assert sum(isinstance(r, StaleSession) for r in results) == 1
    gen = next(r.generation for r in results if not isinstance(r, Exception))
    await store.renew(gen)
    replies = await asyncio.gather(
        *(store.keys(gen, batch(secrets.token_urlsafe())) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(r, StaleSession) for r in replies) == 1
    await db.execute("UPDATE whatsapp_links SET lease_until=clock_timestamp()")
    new = await store.claim("dedicated")
    assert new.generation > gen
    with pytest.raises(StaleSession):
        await store.renew(gen)
    with pytest.raises(StaleSession):
        await store.keys(gen, batch(None, 1))
    with pytest.raises(StaleSession):
        await store.revoke(gen)
    await store.release(gen)
    await store.renew(new.generation)


async def test_ciphertext_swaps_and_rollback(db, binding, monkeypatch):
    from aether.memory import storage

    store = SessionStore(db, Cipher(secrets.token_bytes(32)))
    await store.bind(binding, secrets.token_urlsafe())
    gen = (await store.claim("dedicated")).generation
    with monkeypatch.context() as patch:

        async def fail(*args):
            raise ConnectionError

        patch.setattr(storage, "advance_whatsapp_revision", fail)
        with pytest.raises(ConnectionError):
            await store.keys(gen, batch(secrets.token_urlsafe()))
    assert await db.fetchval("SELECT count(*) FROM whatsapp_keys") == 1
    await store.keys(gen, batch(secrets.token_urlsafe()))
    await db.execute(
        "UPDATE whatsapp_keys SET record_enc=(SELECT record_enc FROM whatsapp_keys ORDER BY id LIMIT 1)"
    )
    failures = 0
    for key in [
        DEVICE,
        Key(namespace="identity", ref="same-address"),
        Key(namespace="session", ref="same-address"),
    ]:
        try:
            await store.keys(gen, Load(revision=1, key=key))
        except RecoveryRequired:
            failures += 1
    assert failures == 2
    await store.release(gen)
    await db.execute(
        "UPDATE whatsapp_links SET binding_enc=(SELECT record_enc FROM whatsapp_keys LIMIT 1)"
    )
    with pytest.raises(RecoveryRequired):
        await store.claim("dedicated")


async def test_unlink_blocks_late_writes_before_cleanup(db, binding):
    store = SessionStore(db, Cipher(secrets.token_bytes(32)))
    await store.bind(binding, secrets.token_urlsafe())
    gen = (await store.claim("dedicated")).generation
    blocker = asyncio.Event()

    async def late_callback():
        await blocker.wait()
        await store.keys(gen, batch(secrets.token_urlsafe()))

    pending = asyncio.create_task(late_callback())
    await store.revoke(gen)
    blocker.set()
    with pytest.raises(StaleSession):
        await pending
    assert await store.claim("dedicated") is None
    assert await db.fetchval("SELECT count(*) FROM whatsapp_keys") == 1
    await store.release(gen)
    assert await store.claim("dedicated") is None
    assert not await db.fetchval("SELECT count(*) FROM whatsapp_keys")


async def test_pending_enrollment_is_fenced_by_disconnect(db, binding):
    store = SessionStore(db, Cipher(secrets.token_bytes(32)))
    generation = await store.reserve()
    assert not await store.linked()
    with pytest.raises(asyncpg.UniqueViolationError):
        await store.reserve()
    await store.revoke(generation)
    with pytest.raises(StaleSession):
        await store.activate(generation, binding, secrets.token_urlsafe())
    assert not await store.linked()
    assert not await db.fetchval("SELECT count(*) FROM whatsapp_keys")
    assert await store.reserve() > generation
