"""Owner review is for one immutable version and one local destination."""

import asyncio
import sys
from uuid import uuid4

import pytest
from test_api_routes import _app, _client
from test_media_store import PNG
from test_memory_access import AUTH
from test_memory_control import _world
from test_work import change, start

from aether.config import MediaConfig
from aether.media.store import MediaStore
from aether.memory.access import LEGACY, at_revision
from aether.memory.work import WorkStore
from aether.proactive.store import ProactiveStore
from aether.scope import AccessChanged

pytestmark = pytest.mark.integration


@pytest.fixture
async def outputs(db):
    world = await _world(db)
    async with world.control.access.change(LEGACY.model_copy(update={"continuity": "local"})):
        pass
    store = WorkStore(world.control.access, enabled=True)
    key = uuid4()
    await store.change(key, start("Report"))
    return store, key, world


async def test_restart_conflict_and_restoring_a_version(outputs, db):
    store, key, _ = outputs
    await store.change(key, change("add_output", 1, title="Summary", draft="  Secret marker\n"))
    assert b"Secret marker" not in await db.fetchval("SELECT body_enc FROM work_items")
    store = WorkStore(store.access, enabled=True)

    async def edit(text):
        return await store.change(key, change("revise_output", 2, output=2, version=1, draft=text))

    results = await asyncio.gather(edit("First"), edit("Second"), return_exceptions=True)
    assert sum(isinstance(r, AccessChanged) for r in results) == 1
    await store.change(key, change("select_output", 3, output=2, version=1))
    page = await store.inspect(key=key)
    assert "Secret marker" not in str(page)
    output = page["items"][0]["outputs"][0]
    assert output["selected"] == 1 and len(output["versions"]) == 2
    preview = await store.change(key, change("preview_output", 4, output=2, version=1))
    assert preview["data"] == b"  Secret marker\n"


async def test_review_binds_content_version_destination_and_consumes_once(outputs):
    store, key, world = outputs
    app = _app(memory_control=world.control)
    app.state.work = store
    url = f"/api/work/{key}"
    async with _client(app) as client:

        async def post(action, revision, **extra):
            return await client.post(
                url,
                json={
                    "action": action,
                    "access_revision": 1,
                    "revision": revision,
                    "output": 2,
                    "version": 1,
                    **extra,
                },
            )

        await store.change(key, change("add_output", 1, title="Memo", draft="original"))
        assert (await post("preview_output", 2)).status_code == 401
        client.headers.update(AUTH)
        preview = await post("preview_output", 2)
        assert preview.content == b"original" and preview.headers["cache-control"] == "no-store"
        grant = {"review": preview.headers["x-output-review"], "destination": "owner-panel"}
        assert (
            await post("download_output", 2, review=grant["review"], destination="elsewhere")
        ).status_code == 422
        assert (await post("request_revision", 2, note="Use metric units")).status_code == 200
        assert (await post("download_output", 2, **grant)).status_code == 409
        assert (await post("revise_output", 3, draft="23 cm")).status_code == 200
        assert (await post("download_output", 4, version=2, **grant)).status_code == 409
        assert (await post("select_output", 4)).status_code == 200
        assert (await post("download_output", 5, **grant)).status_code == 409
        grant["review"] = (await post("preview_output", 5)).headers["x-output-review"]
        responses = await asyncio.gather(*(post("download_output", 5, **grant) for _ in range(2)))
        assert sorted(r.status_code for r in responses) == [200, 409]
        reply = next(r for r in responses if r.status_code == 200)
        assert reply.content == b"original" and reply.headers["content-disposition"].startswith(
            "attachment"
        )
        assert reply.headers["cache-control"] == "no-store"
        # Lost browser acknowledgement: restarting cannot consume the review again.
        app.state.work = WorkStore(store.access, enabled=True)
        assert (await post("download_output", 5, **grant)).status_code == 409
        assert (await post("revise_output", 6, draft="24 cm")).status_code == 200
        history = (await client.get(url)).json()["items"][0]["outputs"][0]
        assert [v["parent"] for v in history["versions"]] == [0, 1, 1]
        assert [v["reviewed"] for v in history["versions"]] == [True, False, False]
        assert not history["request"] and history["selected"] == 3
        assert (await post("preview_output", 7)).content == b"original"


async def test_output_references_are_live_not_copies(db, outputs):
    store, key, world = outputs
    media = MediaStore(db, store.cipher, MediaConfig())
    file = await media.put(PNG, filename="plan.png", origin="generated")
    jobs = ProactiveStore(db, store.cipher, world.audit)
    with at_revision(1):
        job = await jobs.claim(
            skill="research", key="1", label="Report", opportunity={}, day="2026-10-01"
        )
        await jobs.finish(job.id, "Incomplete", status="uncertain")
    app = _app(memory_control=world.control)
    app.state.work = store
    app.state.proactive_store = jobs
    app.state.media_store = media
    url = f"/api/work/{key}"
    async with _client(app) as client:
        client.headers.update(AUTH)

        async def post(action, rev, **kw):
            return await client.post(url, json=change(action, rev, **kw).model_dump())

        args = {"kind": "job", "title": "Analysis", "reference": job.id}
        failed = await post("add_output", 1, **args)
        assert failed.status_code == 409 and "no confirmed result" in failed.text
        await jobs.finish(job.id, "Research marker")
        assert (await post("add_output", 1, **args)).status_code == 200
        assert (
            await post("add_output", 2, title="Map", kind="artifact", reference=file.media_id)
        ).status_code == 200
        row = await db.fetchrow("SELECT * FROM work_items")
        sealed = store.decode(row, None)
        assert "Research marker" not in str(sealed) and "plan.png" not in str(sealed)
        assert not any("draft" in o["versions"][0] for o in sealed["outputs"])
        previews = [await post("preview_output", 3, output=i, version=1) for i in (2, 3)]
        assert [p.content for p in previews] == [b"Research marker", PNG]
        await jobs.finish(job.id, "Replaced")
        await db.execute("DELETE FROM media_blobs")
        for i, p in enumerate(previews, 2):
            assert (await post("preview_output", 3, output=i, version=1)).status_code == 409
            reply = await post(
                "download_output",
                3,
                output=i,
                version=1,
                destination="owner-panel",
                review=p.headers["x-output-review"],
            )
            assert reply.status_code == 409 and "Replaced" not in reply.text
        await store.access.invalidate()
        assert "Analysis" not in str(await store.inspect(key=key))
        assert (await post("preview_output", 3, output=2, version=1)).status_code == 409


async def test_disabled_erasure_invalid_sources_and_bounds(outputs, db):
    from test_work import SCOPE

    from aether.memory.work import WorkChange
    from aether.scope import use_scope

    store, key, _ = outputs
    media = MediaStore(db, store.cipher, MediaConfig())
    with use_scope(SCOPE):
        scoped = await media.put(PNG, origin="generated")
    for file in (
        scoped,
        await media.put(PNG, origin="whatsapp"),
        await media.put(PNG, origin="screen"),
    ):
        with pytest.raises(ValueError):
            await store.change(
                key, change("add_output", 1, title="File", kind="artifact", reference=file.media_id)
            )
    for text in ("password: synthetic-secret", "   ", "é" * 4097):
        with pytest.raises(ValueError):
            await store.change(key, change("add_output", 1, title="Secret", draft=text))
    await store.change(key, change("add_output", 1, title="Keep", draft="é" * 4096))
    for i in range(1, 8):
        await store.change(
            key, change("revise_output", i + 1, output=2, version=i, draft=f"revision {i}")
        )
    with pytest.raises(ValueError):
        await store.change(key, change("revise_output", 9, output=2, version=8, draft="excess"))
    async with store.access.change(LEGACY.model_copy(update={"private": True})):
        pass
    paused = WorkStore(store.access)
    assert "Keep" not in str(await paused.inspect(key=key))
    with pytest.raises(AccessChanged):
        await paused.change(
            key,
            WorkChange(action="preview_output", revision=9, access_revision=2, output=2, version=1),
        )
    await paused.change(
        key, WorkChange(action="remove_output", revision=9, access_revision=2, output=2)
    )
    assert "outputs" not in (await paused.inspect(key=key))["items"][0]
    assert "revision 7" not in str(
        store.decode(await db.fetchrow("SELECT * FROM work_items"), None)
    )


async def test_chat_draft_needs_owner_approval_and_stays_scoped(db, outputs):
    from test_authz_approvals import _make_approvals
    from test_memory_access import _chat
    from test_work import SCOPE

    from aether.agent.tools import register_native_tools
    from aether.llm.types import ToolCall
    from aether.origin import owner_message, use_origin
    from aether.scope import use_scope

    store, _, world = outputs
    key = uuid4()
    kit = _chat(world, db, None)
    loop = kit.loop
    loop._config.continuity_ceiling = "local"
    loop._approvals = await _make_approvals(db)
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=loop._approvals,
        scheduler=kit.scheduler,
        surfaces=None,
        capture_box=kit.capture_box,
        work=store,
    )
    with at_revision(1):
        await store.change(key, start("Brief"), home=SCOPE.key)
    with (
        at_revision(1),
        use_scope(SCOPE),
        use_origin(owner_message({"message_ids": ["a"], "senders": [{"surface": "telegram"}]})),
    ):
        args = {
            "action": "add_output",
            "revision": 1,
            "work_id": str(key),
            "current_title": "Brief",
            "title": "Memo",
            "draft": "Private marker",
        }
        trace = []
        result = await loop._execute(ToolCall("save", "work__change", args), trace=trace)
        assert result.status == "pending", result.content
        assert "Private marker" not in str(trace)
        assert "Private marker" in (await loop._approvals.get(result.pending_ref)).review["preview"]
    assert "outputs" not in (await store.inspect(key=key))["items"][0]
    await loop.decide(result.pending_ref, "approve")
    assert "Private marker" not in str(kit.events.ingested)
    with at_revision(1):
        assert not (await store.inspect(home="elsewhere"))["items"]
        with pytest.raises(AccessChanged):
            await store.change(
                key, change("preview_output", 2, output=2, version=1), home=SCOPE.key
            )
        with (
            use_scope(SCOPE),
            use_origin(owner_message({"message_ids": ["b"], "senders": [{"surface": "telegram"}]})),
        ):
            read = await loop._execute(ToolCall("inspect", "work__inspect", {}), trace=[])
            assert "Memo" in read.content and "Private marker" not in read.content
    await store.change(key, change("forget", 2))
    with pytest.raises(AccessChanged):
        await store.change(key, change("preview_output", 2, output=2, version=1))
    with pytest.raises(LookupError):
        await store.change(
            key,
            change("preview_output", 2, output=2, version=1).model_copy(
                update={"access_revision": 2}
            ),
        )


@pytest.mark.parametrize(
    "transition",
    [
        "pause",
        "cancel",
        "redirect",
        "rename",
        "wait",
        "progress",
        "finish",
        "request_revision",
        "revise_output",
        "remove_output",
    ],
)
async def test_old_review_never_survives_a_work_change(outputs, transition):
    store, key, _ = outputs
    await store.change(key, change("add_output", 1, title="Minutes", draft="Original"))
    target = {"output": 2, "version": 1}
    preview = await store.change(key, change("preview_output", 2, **target))
    fields = {
        "redirect": {"objective": "Prepare a summary"},
        "rename": {"title": "Summary"},
        "wait": {"note": "Check the result"},
        "progress": {"note": "Checked"},
        "finish": {"note": "Confirmed"},
        "request_revision": {**target, "note": "Simplify"},
        "revise_output": {**target, "draft": "Shorter"},
        "remove_output": {"output": 2},
    }
    await store.change(key, change(transition, 2, **fields.get(transition, {})))
    for revision in (2, 3):
        with pytest.raises(AccessChanged):
            await store.change(
                key,
                change(
                    "download_output",
                    revision,
                    **target,
                    review=preview["review"],
                    destination="owner-panel",
                ),
            )
    if transition in ("pause", "cancel", "request_revision"):
        fresh = await store.change(key, change("preview_output", 3, **target))
        with pytest.raises(AccessChanged):
            await store.change(
                key,
                change(
                    "download_output",
                    3,
                    **target,
                    review=fresh["review"],
                    destination="owner-panel",
                ),
            )


async def test_restart_in_independent_process_after_saving_draft(db):
    from aether.memory.crypto import Cipher, generate_key_b64
    from aether.memory.storage import MemoryAccess

    secret = generate_key_b64()
    access = MemoryAccess(db, Cipher.from_b64(secret))
    async with access.change(LEGACY.model_copy(update={"continuity": "local"})):
        pass
    key = uuid4()
    store = WorkStore(access, enabled=True)
    await store.change(key, start("Restart"))
    await store.change(key, change("add_output", 1, title="Plan", draft="Cold process marker"))
    # No fixture, cache or connection is shared with this interpreter.
    script = """
import asyncio, os, sys
from uuid import UUID
from aether.memory.crypto import Cipher
from aether.memory.db import create_pool
from aether.memory.storage import MemoryAccess
from aether.memory.work import WorkStore, WorkChange

async def check():
    pool = await create_pool(os.environ['AETHER_TEST_DATABASE_URL'])
    try:
        access = MemoryAccess(pool, Cipher.from_b64(sys.stdin.read()))
        store = WorkStore(access, enabled=True)
        result = await store.change(UUID(sys.argv[1]), WorkChange(action='preview_output',
            revision=2, access_revision=1, output=2, version=1))
        sys.stdout.buffer.write(result['data'])
    finally:
        await pool.close()

asyncio.run(check())
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(key),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    data, _ = await process.communicate(secret.encode())
    assert process.returncode == 0 and data == b"Cold process marker"
