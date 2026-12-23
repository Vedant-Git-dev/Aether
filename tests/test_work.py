import asyncio
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from continuity_replay import replay
from fakes import FakeProvider
from test_agent_loop import _msg
from test_api_routes import _app, _client
from test_authz_approvals import _make_approvals
from test_eval_continuity import CASES
from test_media_store import PNG
from test_memory_access import AUTH, _chat
from test_memory_control import _world
from test_proactive_store import _claim

from aether.agent.tools import register_native_tools
from aether.config import MediaConfig
from aether.llm.types import ToolCall, Turn
from aether.media.store import MediaStore
from aether.memory.access import LEGACY, at_revision
from aether.memory.crypto import Cipher, CryptoError
from aether.memory.db import run_migrations
from aether.memory.focus import Focus
from aether.memory.storage import MemoryAccess, schema_violations
from aether.memory.views import Views
from aether.memory.work import WorkChange, WorkStore
from aether.origin import owner_message, use_origin
from aether.proactive.store import ProactiveStore
from aether.scope import AccessChanged, RecallScope, use_scope


@pytest.mark.parametrize(
    "case",
    [
        "unrelated-deadline",
        "single-open",
        "ambiguous-target",
        "completion-clears-task",
        "background-update",
        "three-objectives",
    ],
)
async def test_focus_requires_a_matching_commitment(case):
    assert all("wrong-focus" not in step.failures for step in await replay(CASES[case]))


@pytest.fixture
async def work(db):
    world = await _world(db)
    async with world.control.access.change(LEGACY.model_copy(update={"continuity": "delegation"})):
        pass
    return WorkStore(world.control.access, enabled=True), world


def change(action, rev, **fields):
    return WorkChange(action=action, revision=rev, access_revision=1, **fields)


def start(title):
    return change(
        "start", 0, title=title, objective="Review " + title, success="Owner accepts the report"
    )


@pytest.mark.integration
async def test_work_upgrade_recovery_and_rotation(db):
    migration = Path("src/aether/migrations/041_work_items.sql").read_text()
    await db.execute("DROP TABLE work_items")
    await db.execute(migration.split(";")[0])
    await db.execute(migration)
    access = MemoryAccess(db, Cipher(b"x" * 32))
    store = WorkStore(access, enabled=True)
    one, two = uuid4(), uuid4()
    with pytest.raises(AccessChanged):
        await store.change(one, start("Marker"))
    async with access.change(LEGACY.model_copy(update={"continuity": "delegation"})):
        pass
    for key in (one, two):
        await store.change(key, start("Marker"))
    await db.execute(migration)
    upgrade = Path("src/aether/migrations/042_reviewed_methods.sql").read_text()
    await db.execute(upgrade.rsplit("CREATE INDEX", 1)[0])
    await db.execute(upgrade)
    assert not await db.fetchval("SELECT count(method_token) FROM work_items")
    routing = Path("src/aether/migrations/043_delegated_work.sql").read_text()
    await db.execute(routing.split(";")[0])
    await db.execute(routing)
    await db.execute(routing)
    assert not await db.fetchval("SELECT count(*) FROM work_items WHERE delegated")
    assert not await run_migrations(db) and not await schema_violations(db)
    row = await db.fetchrow("SELECT * FROM work_items WHERE id=$1", one)
    assert row["key_version"] == "k1" and b"Marker" not in row["body_enc"]
    reader = WorkStore(
        MemoryAccess(db, Cipher(b"y" * 32, key_id="new", previous={"k1": b"x" * 32})), enabled=True
    )
    page = await reader.inspect(limit=1)
    other = await reader.inspect(cursor=UUID(page["cursor"]))
    assert len(other["items"]) == 1 and page["items"][0]["id"] != other["items"][0]["id"]
    await db.execute("UPDATE work_items SET body_enc=$1 WHERE id=$2", row["body_enc"], two)
    with pytest.raises(CryptoError):
        await reader.inspect(key=two)
    await reader.change(one, change("rename", 1, title="Renamed"))
    assert (await reader.inspect(key=one))["items"][0]["title"] == "Renamed"
    assert await db.fetchval("SELECT key_version FROM work_items WHERE id=$1", one) == "new"


@pytest.mark.integration
async def test_authenticated_panel_conflict_lifecycle_and_erasure(db, work):
    store, world = work
    app = _app(memory_control=world.control)
    app.state.work = store
    key = uuid4()
    url = "/api/work/" + str(key)
    async with _client(app) as client:
        assert (await client.get("/api/work")).status_code == 401
        assert (await client.post(url, json=start("Route").model_dump())).status_code == 401
        client.headers.update(AUTH)
        assert (await client.get("/api/work")).headers["cache-control"] == "no-store"

        async def send(edit):
            return await client.post(url, json=edit.model_dump())

        assert (await send(start("Route"))).status_code == 200
        assert (await send(start("Route"))).status_code == 409
        edits = await asyncio.gather(
            send(change("rename", 1, title="Plan")), send(change("rename", 1, title="Map"))
        )
        assert sorted(r.status_code for r in edits) == [200, 409]
        for edit in (
            change("progress", 2, note="Draft accepted", next_step="Check date"),
            change("wait", 3, note="Choose date"),
            change("pause", 4),
        ):
            assert (await send(edit)).status_code == 200
        assert (await send(change("resume", 5))).status_code == 400
        current = (await client.get(url)).json()["items"][0]
        assert current["status"] == "paused" and current["blocker"] == "Choose date"
        assert current["progress"] == "Draft accepted" and current["next_step"] == "Check date"
        for edit in (
            change("resume", 5, note="Tuesday"),
            change("redirect", 6, objective="Review new route"),
            change("finish", 7, note="I accepted the route"),
            change("reopen", 8),
            change("cancel", 9),
        ):
            assert (await send(edit)).status_code == 200
        assert (await send(change("progress", 9, note="Late update"))).status_code == 409
        assert (await send(change("resume", 10))).status_code == 409
        assert (await send(change("archive", 10))).status_code == 200
        item = (await client.get(url)).json()["items"][0]
        assert item["progress"] == "I accepted the route" and item["decision"] == "Tuesday"
        assert item["status"] == "archived" and not item["selected"]
        assert (await world.control.overview())["work_bytes"] > 0
        app.state.work = WorkStore(store.access)
        async with store.access.change(LEGACY.model_copy(update={"recent": False})):
            pass
        assert (await send(change("forget", 11))).status_code == 409
        assert (
            await send(WorkChange(action="forget", revision=11, access_revision=2))
        ).status_code == 200
        assert (await client.get(url)).status_code == 404
        assert not await db.fetchval("SELECT count(*) FROM focus")
        assert (await send(start("Route"))).status_code == 409
        assert not await db.fetchval("SELECT count(*) FROM work_items")


@pytest.mark.integration
async def test_links_are_not_a_dispatch_or_completion(db, work):
    store, world = work
    job_store = ProactiveStore(db, store.cipher, world.audit)
    job = await _claim(
        job_store, skill="followups", key="a", label="private job", opportunity={}, day="2026-10-17"
    )
    approvals = await _make_approvals(db)
    approval = await approvals.create(tool_name="example", params={"body": "private action"})
    promise = await world.commitments.add(kind="promise", text="private promise")
    media = await MediaStore(db, store.cipher, MediaConfig()).put(PNG, filename="private file")
    key = uuid4()
    await store.change(key, start("Design"))
    app = _app(memory_control=world.control)
    app.state.work = store
    app.state.views = Views(world.index, world.commitments)
    app.state.proactive_store = job_store
    app.state.approvals = approvals
    app.state.media_store = MediaStore(db, store.cipher, MediaConfig())
    async with _client(app) as client:
        client.headers.update(AUTH)
        choices = (await client.get("/api/work/choices")).json()["choices"]
        assert [(c["kind"], c["id"]) for c in choices] == [
            ("commitment", promise.id),
            ("job", job.id),
            ("approval", approval.id),
            ("artifact", media.media_id),
        ]
        for rev, c in enumerate(choices, 1):
            edit = change("link", rev, kind=c["kind"], reference=c["id"])
            assert (
                await client.post("/api/work/" + str(key), json=edit.model_dump())
            ).status_code == 200
    with pytest.raises(ValueError):
        await store.change(key, change("link", 5, kind="job", reference=9999))
    await store.change(key, change("cancel", 5))
    await job_store.finish(job.id, "private result")
    await db.execute("DELETE FROM media_blobs")
    data = (await store.inspect())["items"][0]
    assert data["revision"] == 6 and data["status"] == "cancelled" and not data["selected"]
    assert "private" not in str(data) and len(data["links"]) == 4
    assert "File: unavailable" in data["links"] and "Approval: pending" in data["links"]
    assert (await approvals.get(approval.id)).status == "pending"
    assert not await db.fetchval("SELECT count(*) FROM scheduled_actions")


SCOPE = RecallScope("telegram", "1", "test", "1", "1")


@pytest.mark.integration
async def test_scoped_receipts_survive_restart_and_model_switch(db, work):
    store, world = work

    async def turn(text, number, quote="", model="openai"):
        provider = FakeProvider([Turn(text="Answer")])
        provider.name = model
        kit = _chat(world, db, provider)
        kit.connector._ids = number - 1
        kit.loop._focus = Focus(db, store.cipher)
        kit.loop._work = WorkStore(store.access, enabled=True)
        kit.loop._views = Views(world.index, world.commitments)
        kit.loop._config.continuity_ceiling = "local"
        await kit.loop.handle_inbound(
            replace(_msg(text, reply_to_id=quote, reply_to_text="forged"), message_id=str(number))
        )
        await kit.loop._tick()
        return await store.focus.get(SCOPE.key)

    state = await turn("Ordinary topic", 1)
    assert (
        state.last_exchange == "1"
        and not state.active_work
        and not (await store.inspect())["items"]
    )
    keys = [uuid4() for _ in range(3)]
    for i, (key, title) in enumerate(zip(keys, ["Bridge", "Library", "Garden"], strict=True), 2):
        with at_revision(1):
            await store.change(key, start(title), home=SCOPE.key)
        state = await turn(title, i)
        assert state.anchors[0]["work"] == str(key)
    assert state.recent_work == list(map(str, reversed(keys)))
    await world.commitments.add(kind="task", text="Weather", urgency=1)
    state = await turn("Weather", 5)
    assert state.active_work == str(keys[2]) and state.open_task is None
    assert not state.anchors[0]["work"]
    state = await turn("Back", 6, "unknown")
    assert state.active_work == str(keys[2])
    state = await turn("Back", 7, "m2", "anthropic")
    assert state.active_work == str(keys[0])
    with at_revision(1):
        assert not (await store.inspect(home="elsewhere"))["items"]
        with pytest.raises(LookupError):
            await store.change(keys[0], change("cancel", 1), home="elsewhere")
        await store.change(keys[0], change("cancel", 1), home=SCOPE.key)
    state = await turn("Again", 8, "m2")
    assert not state.active_work and str(keys[0]) not in str(state.anchors)
    assert len((await store.inspect())["items"]) == 3
    await store.access.invalidate()
    assert not await store.focus.get(SCOPE.key)
    with at_revision(1), pytest.raises(AccessChanged):
        await store.change(keys[1], change("rename", 1, title="Stale"), home=SCOPE.key)


@pytest.mark.integration
async def test_direct_chat_change_runs_but_custom_review_still_checks_revision(db, work):
    from aether.authz.policy import Policy
    from aether.config import AuthzRule

    store, world = work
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
    args = {"action": "start", "revision": 0, "title": "Marker", "objective": "Prepare report"}
    call = ToolCall("first", "work__change", args)
    with (
        at_revision(1),
        use_scope(SCOPE),
        use_origin(owner_message({"message_ids": ["a"], "senders": [{"surface": "telegram"}]})),
    ):
        trace = []
        result = await loop._execute(call, trace=trace)
        assert "Marker" not in str(trace)
        assert result.status == "ok", result.content
        assert not result.pending_ref
    item = (await store.inspect())["items"][0]
    assert item["title"] == "Marker"
    assert "Marker" not in str(kit.events.ingested)
    loop._policy = Policy([AuthzRule(tool_pattern=r"work.*change", decision="approve")])
    with (
        at_revision(1),
        use_scope(SCOPE),
        use_origin(owner_message({"message_ids": ["b"], "senders": [{"surface": "telegram"}]})),
    ):
        trace = []
        read = await loop._execute(ToolCall("read", "work__inspect", {}), trace=trace)
        assert "Marker" in read.content and "Marker" not in str(trace)
        result = await loop._execute(
            ToolCall(
                "pause",
                "work__change",
                {
                    "work_id": item["id"],
                    "revision": 1,
                    "current_title": "Marker",
                    "action": "pause",
                },
            )
        )
        assert result.status == "pending"
    pending = await loop._approvals.get(result.pending_ref)
    assert pending.review["fields"]["current_objective"] == "Prepare report"
    assert item["id"] not in pending.review["preview"] and pending.params["work_id"] == item["id"]
    await store.change(UUID(item["id"]), change("cancel", 1))
    await loop.decide(result.pending_ref, "approve")
    assert (await store.inspect())["items"][0]["status"] == "cancelled"


@pytest.mark.integration
async def test_delayed_focus_cannot_restore_work_or_change_after_revocation(work):
    store, _ = work
    key = uuid4()
    with at_revision(1):
        await store.change(key, start("Orchard"), home=SCOPE.key)
        previous = await store.focus.get(SCOPE.key)
        with use_scope(None), pytest.raises(AccessChanged):
            await store.change(key, change("pause", 1))
        await store.change(key, change("cancel", 1), home=SCOPE.key)
        await store.focus.record_turn(
            SCOPE.key,
            work=store,
            selection=previous.selected_at,
            reply_ref="late",
            exchange="sent",
            text="Orchard",
        )
        state = await store.focus.get(SCOPE.key)
        assert not state.active_work and not state.anchors
        await store.access.invalidate()
        await store.focus.record_turn(
            SCOPE.key, work=store, selection=None, reply_ref="late", exchange="sent"
        )
        assert not await store.focus.get(SCOPE.key)


@pytest.mark.integration
async def test_focus_bounds_and_explicit_expired_selection(work):
    from datetime import timedelta

    store, _ = work
    with at_revision(1):
        for n in range(9):
            key = uuid4()
            await store.change(key, start(f"Orchard {n}"), home=SCOPE.key)
            last = await store.focus.get(SCOPE.key)
            await store.focus.record_turn(
                SCOPE.key,
                work=store,
                selection=last.selected_at,
                reply_ref=str(n),
                exchange=f"ex{n}",
                text="Orchard",
            )
        state = await store.focus.get(SCOPE.key)
        assert len(state.recent_work) == 5 and len(state.anchors) == 8
        state.selected_at -= timedelta(hours=24)
        assert not state.target("") and not state.target("0") and state.target("8") == str(key)
        await store.focus.save(SCOPE.key, state)
        await store.change(key, change("select", 1), home=SCOPE.key)
        assert (await store.focus.get(SCOPE.key)).target("") == str(key)


def test_topic_hint_is_not_an_action_target_and_requires_a_live_unique_label(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from aether.memory.commitment_focus import commitment_focus
    from aether.memory.commitments import Commitment
    from aether.memory.focus import FocusState
    from aether.memory.query import resolve_reference

    now = datetime.now(UTC)
    music = Commitment(33, "task", "open", "Music", now, None, None, now)
    other = replace(music, id=34, text="Invoices")
    hint = commitment_focus("Practice piano.", [music, other], now=now)
    assert hint == {"summary": "Music", "hint_only": True}
    assert commitment_focus("Practice piano.", [other, music], now=now) == hint
    assert commitment_focus("Practice piano.", [other], now=now) is None
    assert commitment_focus("Practice piano.", [music, replace(music, id=38)], now=now) is None
    assert commitment_focus("Practice piano.", [music], now=now, quoted=True) is None
    prior = FocusState(open_task=hint, updated_at=now)
    resolved, ask, _ = resolve_reference("Send it", prior)
    assert resolved is None and ask
    assert commitment_focus("Resume", [other], now=now, prior=prior) is None
    assert commitment_focus("Resume", [music, replace(music, id=38)], now=now, prior=prior) is None
    assert commitment_focus("Resume", [music], now=now + timedelta(hours=24), prior=prior) is None
    assert commitment_focus("Resume", [music], now=now - timedelta(hours=1), prior=prior) is None
    exact = commitment_focus("Check music", [music], now=now)
    assert exact["commitment_id"] == music.id
    prior.open_task = exact
    assert commitment_focus("Continue", [replace(music, id=35)], now=now, prior=prior) is None

    def missing():
        raise FileNotFoundError

    monkeypatch.setattr("aether.memory.commitment_focus._vocabulary", missing)
    assert commitment_focus("Practice piano.", [music], now=now) is None
    assert commitment_focus("Check music", [music], now=now) == exact
