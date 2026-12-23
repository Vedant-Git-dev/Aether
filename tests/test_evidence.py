import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fakes import FakeProvider
from test_agent_loop import _msg
from test_api_routes import _app, _client
from test_memory_access import AUTH, _chat
from test_memory_control import _world

from aether.agent.tools import _declared_spec, register_native_tools
from aether.llm.types import ToolCall, Turn, WireSpec
from aether.memory.access import LEGACY, at_revision
from aether.memory.crypto import Cipher, CryptoError
from aether.memory.db import run_migrations
from aether.memory.evidence import Passage
from aether.memory.storage import MemoryAccess, schema_violations
from aether.origin import owner_message, use_origin
from aether.scope import RecallScope, use_scope
from aether.tools.result import ToolOutcome
from aether.web import FetchedPage, WebTools
from aether.workspace.store import Workspace

URL = "https://example.org/report"
SCOPE = RecallScope("telegram", "owner", "first", "chat", "1")
SPEC = _declared_spec(WireSpec("web_fetch", "test"))


def page(text="marker", url=URL):
    return ToolOutcome("ok", text, passage=Passage.public_page(url, text, partial=False))


def test_sensitive_and_unbounded_results_are_not_passages():
    for url in (
        "https://user:p@site.org",
        URL + "?signature=private",
        URL + "#secret",
        "http://example.org",
    ):
        assert page(url=url).passage is None
    assert page("password=secretword").passage is None
    assert page("é" * 2049).passage is None
    assert page("é" * 2048).passage.excerpt == "é" * 2048
    assert page("text\n\n" + "é" * 2048).passage.excerpt == "text"


@pytest.mark.integration
@pytest.mark.parametrize("enabled", [False, True])
async def test_shadow_turn_and_owner_inspection(db, monkeypatch, enabled):
    world = await _world(db)
    access = world.control.access
    async with access.change(LEGACY.model_copy(update={"continuity": "local"})):
        pass
    workspace = Workspace(db, cipher=access.cipher)
    await workspace.write_raw("identity", "workspace-marker")
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall("load", "tools__load", {"ids": ["workspace.read", "web.fetch"]})
                ]
            ),
            Turn(
                tool_calls=[
                    ToolCall("first", "workspace__read", {"file": "identity"}),
                    ToolCall("second", "web__fetch", {"url": URL}),
                ]
            ),
            Turn(text="Done."),
        ]
    )
    kit = _chat(world, db, provider)
    config = kit.loop._config
    if enabled:
        config.continuity_ceiling = "local"
    web = WebTools(resolver=None, counters=None, config=config)
    monkeypatch.setattr(
        "aether.web.fetch_page",
        AsyncMock(
            return_value=FetchedPage(
                "T", URL, "Exact: 01.20\n\n" + "x" * 4097, False, "text/plain", public=True
            )
        ),
    )
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=None,
        capture_box=kit.capture_box,
        workspace=workspace,
        web=web,
    )
    await kit.loop.handle_inbound(replace(_msg("compare"), message_id="first"))
    await kit.loop._tick()
    assert [r.status for r in provider.calls[-1][1][-1].blocks] == ["ok", "ok"]
    rows = await db.fetch("SELECT * FROM work_evidence")
    assert len(rows) == (2 if enabled else 0)
    if not enabled:
        return
    for row in rows:
        assert (
            row["key_version"] == "k1"
            and b"Exact" not in row["body_enc"]
            and b"example.org" not in row["body_enc"]
        )
        body = access.evidence._body(row)
        assert "workspace-marker" not in repr(body) and "cursor" not in body
        with pytest.raises(CryptoError):
            access.evidence._body({**row, "id": row["id"] + 1})
    async with _client(_app(None, memory_control=world.control)) as client:
        resp = await client.get("/api/memory/claims", headers=AUTH)
        assert resp.headers["cache-control"] == "no-store"
        claims = resp.json()["claims"]
        assert {item["plain"] for item in claims} == {
            "Workspace reference: IDENTITY.md",
            "Partial web excerpt: Exact: 01.20",
        }
        await workspace.write_raw("identity", "new")
        (remaining,) = await access.evidence.inspect()
        assert remaining["plain"].startswith("Partial")
        payload = {"kind": "evidence", "id": remaining["id"]}
        assert (await client.post("/api/memory/forget", json=payload)).status_code == 401
        assert (
            await client.post("/api/memory/forget", headers=AUTH, json=payload)
        ).status_code == 200
        assert not await access.evidence.inspect()


@pytest.mark.integration
async def test_upgrade_retries_quota_and_invalidation(db):
    migration = Path("src/aether/migrations/040_work_evidence.sql").read_text()
    await db.execute("DROP TABLE work_evidence")
    await db.execute(migration.split(";")[0])
    await db.execute(migration)
    assert not await run_migrations(db) and not await schema_violations(db)
    access = MemoryAccess(db, Cipher(b"a" * 32))
    async with access.change(LEGACY.model_copy(update={"continuity": "local"})):
        pass

    async def save(i, *, exchange="same", quota=2**21, url=URL):
        with use_origin(owner_message({"message_ids": [exchange]})):
            return await access.evidence.capture(SPEC, page(str(i), url), quota=quota)

    with use_scope(SCOPE), at_revision(1):
        ids = await asyncio.gather(*(save(1) for _ in range(4)))
        assert ids[0] and len(set(ids)) == 1
        before = await db.fetchval("SELECT expires_at FROM work_evidence")
        assert await save(1, exchange="next") == ids[0]
        assert await db.fetchval("SELECT expires_at FROM work_evidence") == before
        assert await save(2) and await save(3) and not await save(4)
        for i in range(4, 20):
            assert await save(i, exchange=str(i))
        assert await db.fetchval("SELECT count(*) FROM work_evidence") == 16
        for i in range(65):
            assert await save(i, exchange=f"e{i}", url=URL + str(i))
        assert await db.fetchval("SELECT count(*) FROM work_evidence") == 64
        assert await save(100, exchange="new", quota=1000)
        assert (
            await db.fetchval(
                "SELECT SUM(octet_length(body_enc)+32*cardinality(exchange_tokens)) FROM work_evidence"
            )
            <= 1000
        )
        await db.execute("UPDATE work_evidence SET expires_at=now()-interval '1 minute'")
        await MemoryAccess(db, access.cipher).evidence.cleanup()
        assert not await db.fetchval("SELECT count(*) FROM work_evidence")
        assert await save(1)
        await access.invalidate()
        assert not await save(1) and not await db.fetchval("SELECT count(*) FROM work_evidence")


@pytest.mark.integration
async def test_only_reviewed_scoped_successes_can_be_saved(db):
    access = MemoryAccess(db, Cipher(b"a" * 32))
    async with access.change(LEGACY.model_copy(update={"continuity": "local"})):
        pass

    async def save(result, spec=SPEC):
        return await access.evidence.capture(spec, result, quota=2048)

    with at_revision(1), use_origin(owner_message({"message_ids": ["one"]})):
        assert not await save(page())
        with use_scope(SCOPE):
            for status in ("partial", "error", "refused", "pending", "uncertain", "empty"):
                assert not await save(replace(page(), status=status))
            assert not await save(replace(page(), cursor="never"))
            assert not await save(ToolOutcome.ok("untyped"))
            assert not await save(page(), _declared_spec(WireSpec("web_search", "test")))
            assert not await save(page(), _declared_spec(WireSpec("edit_video", "test")))
            assert await save(page())
        rotated = MemoryAccess(db, Cipher(b"b" * 32, key_id="new", previous={"k1": b"a" * 32}))
        await rotated.evidence.cleanup()
        assert not await access.evidence.inspect()


@pytest.mark.integration
async def test_scoped_inspection_after_restart_and_source_forget(db):
    from aether.memory.inbound import inbound_key

    world = await _world(db)
    access = world.control.access
    async with access.change(LEGACY.model_copy(update={"continuity": "local"})):
        pass
    with use_scope(SCOPE), at_revision(1), use_origin(owner_message({"message_ids": ["a"]})):
        event = await world.events.ingest(
            source="telegram",
            kind="chat_message",
            owner_chat=True,
            payload={"text": "question", "chat_ref": "chat"},
            dedup_key=inbound_key("telegram", "chat", "a", ""),
        )
        assert await access.evidence.capture(SPEC, page(), quota=4096)
    store = MemoryAccess(db, access.cipher).evidence
    assert (await world.control.overview())["temporary_source_bytes"] > 0
    with use_origin(owner_message({"message_ids": ["later"]})), at_revision(1):
        with use_scope(replace(SCOPE, account="other")):
            assert not await store.inspect(exchange="a", spec=SPEC)
        with use_scope(SCOPE):
            assert not await store.inspect()
            assert not await store.inspect(exchange="other", spec=SPEC)
            assert not await store.inspect(exchange="a", spec=replace(SPEC, revision="different"))
            assert (await store.inspect(exchange="a", spec=SPEC))[0][
                "plain"
            ] == "Web excerpt: marker"
    assert await world.control.forget_event(event.event_id)
    assert not await store.inspect()


@pytest.mark.integration
async def test_owner_byte_cap_across_conversations(db):
    access = MemoryAccess(db, Cipher(b"a" * 32))
    async with access.change(LEGACY.model_copy(update={"continuity": "local"})):
        pass
    with at_revision(1):
        for i in range(510):
            with (
                use_scope(replace(SCOPE, conversation=str(i // 60))),
                use_origin(owner_message({"message_ids": [str(i)]})),
            ):
                assert await access.evidence.capture(
                    SPEC, page("x" * 4096, URL + str(i)), quota=8 * 1024 * 1024
                )
    count, used = await db.fetchrow(
        "SELECT count(*),sum(octet_length(body_enc)+32*cardinality(exchange_tokens)) FROM work_evidence"
    )
    assert 0 < count < 510 and 2 * 1024 * 1024 - 6000 < used <= 2 * 1024 * 1024
