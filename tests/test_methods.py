"""Method review with the production work, approval, reader and delivery paths."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from eval_continuity import HELD_OUT
from test_api_routes import _app, _client
from test_authz_approvals import _make_approvals
from test_memory_access import AUTH, _chat
from test_memory_control import _world
from test_query_pipeline_loop import _working_context
from test_work import SCOPE, change, start

from aether.agent.tools import register_native_tools
from aether.llm.types import ToolCall
from aether.memory import methods
from aether.memory.access import LEGACY, at_revision
from aether.memory.work import WorkStore
from aether.origin import owner_message, use_origin
from aether.scope import use_scope

pytest_plugins = ("test_scoped_recall",)
pytestmark = pytest.mark.integration
GUIDE = {
    "purpose": "Review a request",
    "steps": "Compare the two independent sources",
    "checks": "Mark missing units",
    "exclusions": "Do not reuse old figures",
    "reach": "matching",
}


async def seed(store, home=SCOPE.key):
    key = uuid4()
    with at_revision(1):
        await store.change(key, start("Reference"), home=home)
        for i, note in enumerate(("Counted 001.20 units", "Verified the original"), 1):
            await store.change(key, change("progress", i, note=note), home=home)
    return key


async def test_owner_review_is_sealed_bounded_and_reversible(db):
    world = await _world(db)
    async with world.control.access.change(LEGACY.model_copy(update={"continuity": "learning"})):
        pass
    store = WorkStore(world.control.access, enabled=True, learning=True)
    key = await seed(store)
    app = _app(memory_control=world.control)
    app.state.work = store
    async with _client(app) as client:
        url = "/api/work/" + str(key)
        client.headers.update(AUTH)

        async def inspect():
            result = await client.get(url)
            assert result.headers["cache-control"] == "no-store"
            return result.json()["items"][0]

        async def edit(action, rev, **fields):
            return await client.post(url, json=change(action, rev, **fields).model_dump())

        item = await inspect()
        assert item == await inspect() and "001.20" in item["suggestion"]["steps"]
        assert "method" not in item and item["suggestion"]["reach"] == "local"
        assert (await edit("accept_method", 3, steps="Only steps")).status_code == 400
        changes = await asyncio.gather(*(edit("accept_method", 3, **GUIDE) for _ in range(2)))
        assert sorted(r.status_code for r in changes) == [200, 409]
        assert (await inspect())["method"] == GUIDE
        blob = await db.fetchval("SELECT body_enc FROM work_items")
        token = await db.fetchval("SELECT method_token FROM work_items")
        assert len(token) == 32 and b"Owner accepts" not in token
        assert b"001.20" not in blob and GUIDE["steps"].encode() not in blob
        narrow = dict(GUIDE, reach="local", steps="Verify one result")
        assert (await edit("revise_method", 4, **narrow)).status_code == 200
        assert (await inspect())["previous_method"] == GUIDE
        assert not await db.fetchval("SELECT method_token FROM work_items")
        assert (await edit("restore_method", 5)).status_code == 200
        assert (await inspect())["method"] == GUIDE
        async with store.access.change(LEGACY.model_copy(update={"personalization": False})):
            pass
        assert (await edit("remove_method", 6)).status_code == 409
        assert "revise_method" not in (await inspect())["actions"]
        assert (
            await client.post(
                url, json={"action": "remove_method", "access_revision": 2, "revision": 6}
            )
        ).status_code == 200
        assert GUIDE["steps"] not in str(await inspect())
        assert not await db.fetchval("SELECT method_token FROM work_items")
        assert (
            await client.post(url, json={"action": "forget", "access_revision": 2, "revision": 7})
        ).status_code == 200
    assert not await db.fetchval("SELECT count(*) FROM work_items")


async def test_dismissal_survives_restart_and_repetition(db):
    world = await _world(db)
    async with world.control.access.change(LEGACY.model_copy(update={"continuity": "learning"})):
        pass
    store = WorkStore(world.control.access, enabled=True, learning=True)
    key = await seed(store)
    await store.change(key, change("reject_method", 3))
    restart = WorkStore(store.access, enabled=True, learning=True)
    for i in range(4, 16):
        await restart.change(key, change("progress", i, note=f"Owner confirmation {i // 2}"))
    item = (await restart.inspect())["items"][0]
    assert "suggestion" not in item and len(item["confirmations"]) == 8
    with pytest.raises(ValueError):
        await restart.change(key, change("accept_method", 16, **GUIDE))
    await restart.change(key, change("redirect", 16, objective="New purpose"))
    assert "confirmations" not in (await restart.inspect())["items"][0]


def test_suggestion_expires_without_a_timer_or_stored_draft():
    body = {"title": "Planning"}
    for i in range(12):
        methods.confirm(body, change("progress", i + 1, note=f"Check {i}"))
    assert len(body["confirmed"]) == 8 and methods.suggestion(body)
    methods.confirm(body, change("progress", 14, note="password: synthetic-secret"))
    assert "synthetic-secret" not in str(body)
    for row in body["confirmed"][:-1]:
        row["time"] = (datetime.now(UTC) - timedelta(days=31)).timestamp()
    assert methods.suggestion(body) is None and "suggestion" not in body


async def test_chat_method_requires_exact_fresh_review(db):
    world = await _world(db)
    async with world.control.access.change(LEGACY.model_copy(update={"continuity": "learning"})):
        pass
    store = WorkStore(world.control.access, enabled=True, learning=True)
    key = await seed(store)
    kit = _chat(world, db, None)
    loop = kit.loop
    loop._config.continuity_ceiling = "learning"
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
    with (
        at_revision(1),
        use_scope(SCOPE),
        use_origin(owner_message({"message_ids": ["a"], "senders": [{"surface": "telegram"}]})),
    ):
        read = await loop._execute(ToolCall("read", "work__inspect", {}), trace=[])
        assert "Unapproved draft" in read.content
        args = dict(
            action="accept_method", current_title="Reference", revision=3, work_id=str(key), **GUIDE
        )
        trace = []
        result = await loop._execute(ToolCall("review", "work__change", args), trace=trace)
        assert result.status == "pending", result.content
        pending = await loop._approvals.get(result.pending_ref)
        assert (
            GUIDE["steps"] in pending.review["preview"]
            and "identical success criteria" in pending.review["preview"]
        )
        assert GUIDE["steps"] not in str(trace)
    assert "method" not in (await store.inspect())["items"][0]
    await loop.decide(result.pending_ref, "approve")
    assert (await store.inspect())["items"][0]["method"] == GUIDE
    assert not await db.fetchval("SELECT count(*) FROM scheduled_actions")
    assert GUIDE["steps"] not in str(kit.events.ingested)


def enable(kit):
    kit.loop._config.continuity_ceiling = "learning"
    kit.loop._work.learning = True


async def test_consistent_planning_inputs_on_held_out_requests(conversation, db):
    run, fetch, local = conversation
    store = WorkStore(local.access, enabled=True, learning=True)
    key = await seed(store)
    await store.change(key, change("accept_method", 3, **GUIDE))
    # Compare required planning fields, never score a scripted model reply.
    tasks = [
        case.steps[0].text
        for case in HELD_OUT
        if case.family not in ("private", "scope") and case.steps[0].text
    ][:10]
    assert len(tasks) == 10
    for number, task in enumerate(tasks, 1):
        target = uuid4()
        with at_revision(1):
            await store.change(target, start("Review " + str(number)), home=SCOPE.key)
        before, _ = await run(number * 2, task)
        await store.change(target, change("select", 1))
        after, kit = await run(number * 2 + 1, task, setup=enable)
        assert len(before.calls) == len(after.calls) == 1
        assert GUIDE["steps"] not in _working_context(before)
        assert all(
            GUIDE[field] in _working_context(after)
            for field in ("purpose", "steps", "checks", "exclusions")
        )
        assert GUIDE["steps"] not in str(kit.traces.created)
        assert {tool.name for tool in before.calls[0][2]} == {
            tool.name for tool in after.calls[0][2]
        }
    assert not fetch.await_count and not await db.fetchval("SELECT count(*) FROM write_operations")
    assert not await db.fetchval("SELECT count(*) FROM scheduled_actions")


async def test_narrow_scope_and_revoke_during_generation(conversation):
    run, _, local = conversation
    store = WorkStore(local.access, enabled=True, learning=True)
    key = await seed(store)
    other = await seed(store, "unrelated")
    await store.change(other, change("accept_method", 3, **GUIDE))
    await store.change(key, change("accept_method", 3, **dict(GUIDE, reach="local")))
    target = uuid4()
    with at_revision(1):
        await store.change(target, start("Hillside"), home=SCOPE.key)
    before, _ = await run(1, "Hillside", setup=enable)
    assert GUIDE["steps"] not in _working_context(before)
    await store.change(key, change("revise_method", 4, **GUIDE))

    def revoke(kit):
        enable(kit)
        provider = kit.loop._providers.for_role("reasoning")
        complete = provider.complete

        async def interrupt(*args, **kwargs):
            result = await complete(*args, **kwargs)
            # A separate authenticated panel request has no model context.
            import contextvars

            await asyncio.create_task(
                store.change(key, change("remove_method", 5)), context=contextvars.Context()
            )
            return result

        provider.complete = interrupt

    after, kit = await run(2, "Hillside", setup=revoke)
    assert GUIDE["steps"] in _working_context(after) and not kit.connector.sent
    final, _ = await run(3, "Hillside", setup=enable)
    assert GUIDE["steps"] not in _working_context(final)


async def test_failed_guided_reply_never_replayed_after_removal(conversation, db):
    from unittest.mock import AsyncMock

    run, _, local = conversation
    store = WorkStore(local.access, enabled=True, learning=True)
    key = await seed(store)
    await store.change(key, change("accept_method", 3, **GUIDE))

    def fail(kit):
        enable(kit)
        kit.connector.send_to_user = AsyncMock(side_effect=RuntimeError("Disconnected"))

    provider, kit = await run(1, "Reference", setup=fail)
    assert GUIDE["steps"] in _working_context(provider)
    assert await db.fetchval("SELECT status FROM deliveries") == "abandoned"
    await store.change(key, change("remove_method", 4))
    await kit.loop._redeliver_failed()
    kit.connector.send_to_user.assert_awaited_once()


async def test_ambiguous_or_cancelled_sources_are_not_applied(conversation):
    run, _, local = conversation
    store = WorkStore(local.access, enabled=True, learning=True)
    one, two = await seed(store), await seed(store)
    for key in (one, two):
        await store.change(key, change("accept_method", 3, **GUIDE))
    with at_revision(1):
        await store.change(uuid4(), start("Museum"), home=SCOPE.key)
    ambiguous, _ = await run(1, "Museum", setup=enable)
    assert GUIDE["steps"] not in _working_context(ambiguous)
    await store.change(one, change("cancel", 4))
    single, _ = await run(2, "Museum", setup=enable)
    assert GUIDE["steps"] in _working_context(single)
    await store.change(two, change("pause", 4))
    none, _ = await run(3, "Museum", setup=enable)
    assert GUIDE["steps"] not in _working_context(none)
