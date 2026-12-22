"""Exercise deployment changes independently of owner permission."""

from uuid import uuid4

import pytest
from pydantic import ValidationError
from test_api_routes import _app, _client
from test_evidence import SCOPE, SPEC, page
from test_memory_access import AUTH
from test_memory_control import _world
from test_work import start

from aether.chat.ws import ChatHistory
from aether.config import AppConfig
from aether.memory.access import LEGACY, at_revision
from aether.memory.crypto import Cipher, CryptoError
from aether.memory.deliveries import Deliveries
from aether.memory.storage import MemoryAccess
from aether.memory.work import WorkChange, WorkStore
from aether.origin import owner_message, use_origin
from aether.proactive.attention import Attention
from aether.scope import AccessChanged, use_scope

pytestmark = pytest.mark.integration


async def test_unrelated_revision_is_not_consent(db):
    world = await _world(db)
    access = world.control.access
    await access.invalidate()
    store = WorkStore(access, enabled=True, learning=True)
    assert not (await store.inspect())["enabled"]
    with pytest.raises(AccessChanged):
        await store.change(uuid4(), start("Not allowed"))
    with at_revision(1), use_scope(SCOPE), use_origin(owner_message({"message_ids": ["1"]})):
        assert not await access.evidence.capture(SPEC, page(), quota=10000)
        state = await store.focus.record_turn(
            SCOPE.key, work=store, exchange="one", reply_ref="two", entities=[123]
        )
        assert not state.anchors and not state.last_exchange
    app = _app(memory_control=world.control)
    app.state.work = store
    async with _client(app) as client:
        assert (await client.get("/api/work/choices", headers=AUTH)).status_code == 409
    assert (await access.read())[1] == LEGACY


@pytest.mark.parametrize("legacy", [False, True])
async def test_owner_opt_in_and_restrictive_restart(db, legacy):
    world = await _world(db)
    access = world.control.access
    cipher = access.cipher
    if legacy:
        # An installation with saved choices but no continuity choice.
        blob = cipher.encrypt_json(
            LEGACY.model_dump(exclude={"continuity"}), "memory_access:controls_enc:1:7"
        )
        await db.execute(
            "UPDATE memory_access SET revision=7, controls_enc=$1,key_version=$2",
            blob,
            cipher.key_id,
        )
        await ChatHistory(db, cipher).append("telegram", "in", "unbound-marker")
    config = AppConfig()
    assert config.continuity_ceiling == "off"
    with pytest.raises(ValidationError):
        AppConfig(continuity_ceiling="local")
    app = _app(config=config, memory_control=world.control)
    store = WorkStore(
        access,
        enabled=True,
        learning=True,
        config=config,
        endpoints=lambda: {"telegram": (SCOPE, "session")},
    )
    app.state.work = store
    key = uuid4()
    url = "/api/memory/controls"
    indexed = []
    async with _client(app) as client:
        client.headers.update(AUTH)
        state = (await client.get(url)).json()
        assert state["preferences"]["continuity"] == "off"

        async def choose(level, **fields):
            return await client.put(
                url,
                json={
                    **state,
                    "ceiling": "delegation",
                    "preferences": {**state["preferences"], "continuity": level, **fields},
                },
            )

        assert (await choose("local")).status_code == 409
        config.continuity_ceiling = "delegation"
        config.proactive.enabled = True
        await access.reconcile_ceiling(config.continuity_ceiling)
        assert not (await store.inspect())["enabled"]
        assert (await choose("handoff")).status_code == 409
        assert (await choose("local", connected=False)).status_code == 409
        assert (await choose("unknown")).status_code == 422
        for level in ("local", "learning", "handoff", "delegation"):
            response = await choose(level)
            assert response.status_code == 200
            assert (await choose(level)).status_code == 409
            state = response.json()
            rev = state["revision"]
            assert state["preferences"]["continuity"] == level
            if level == "local":
                await store.change(
                    key, start("sealed-marker").model_copy(update={"access_revision": rev})
                )
                with pytest.raises(AccessChanged):
                    await store.change(
                        key,
                        WorkChange(
                            action="preview_handoff",
                            revision=1,
                            access_revision=rev,
                            endpoint="telegram",
                        ),
                    )
            with (
                at_revision(rev),
                use_scope(SCOPE),
                use_origin(owner_message({"message_ids": ["one"]})),
            ):
                assert not await ChatHistory(db, cipher).recent(scoped=True)
                assert not await access.evidence.capture(
                    SPEC, page(url="https://example.org/?token=hidden"), quota=10000
                )
                assert await access.evidence.capture(SPEC, page(), quota=10000)
            item = (await store.inspect())["items"][0]
            assert ("preview_handoff" in item["actions"]) == (level in ("handoff", "delegation"))
            assert (await Attention(store, None, connected=set).review())["available"] == (
                level == "delegation"
            )
            world.events.access = access
            world.events.learn_threads = True
            event = await world.events.ingest(
                source="mail", kind="mail", payload={"thread_id": "test", "body": level}
            )
            indexed.append(event.event_id)
            await world.vectors.wait_idle()
            assert bool((await world.events.get(event.event_id)).meta.get("thread_learning")) == (
                level != "local"
            )
    queued = await Deliveries(db, cipher).record_queued("telegram", "pending-marker")
    with pytest.raises(RuntimeError):
        async with access.change(LEGACY, expected=rev):
            raise RuntimeError("interrupted before commit")
    assert await access.current(rev) and await access.evidence.inspect()
    rotated = Cipher(b"z" * 32, key_id="next", previous={"k1": b"y" * 32})
    with pytest.raises(CryptoError):
        await MemoryAccess(db, rotated).reconcile_ceiling("off")
    restored = MemoryAccess(db, cipher)
    await restored.reconcile_ceiling("off")
    await restored.reconcile_ceiling("delegation")
    assert await restored.read() == (rev + 1, LEGACY)
    assert not await restored.evidence.inspect()
    assert (await Deliveries(db, cipher).get(queued.id)).status == "abandoned"
    # Only the four permitted new mail events, never the unbound chat.
    chunks = await db.fetch("SELECT event_id, scope_token FROM memory_chunks ORDER BY id")
    assert [row["event_id"] for row in chunks] == indexed
    assert all(row["scope_token"] == cipher.blind_token("chunk.scope", "") for row in chunks)
    assert not await db.fetchval("SELECT count(*) FROM chat_messages WHERE scope_token IS NOT NULL")
    assert len(await ChatHistory(db, cipher).recent()) == int(legacy)
    disabled = WorkStore(restored)
    assert (await disabled.inspect())["items"][0]["title"] == "sealed-marker"
    with pytest.raises(AccessChanged):
        await store.change(uuid4(), start("stale").model_copy(update={"access_revision": rev}))
    await disabled.change(key, WorkChange(action="cancel", revision=1, access_revision=rev + 1))
    await disabled.change(key, WorkChange(action="forget", revision=2, access_revision=rev + 1))
    assert not (await WorkStore(MemoryAccess(db, cipher), enabled=True).inspect())["items"]
