"""Owner-scoped local checks through the real worker and daily ledger."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_proactive_store import _make_store
from test_work import change, start
from test_work import work as work

from aether.config import AppConfig
from aether.counters import DailyCounters, today
from aether.memory.work import WorkStore
from aether.proactive import Budget, ProactiveWorker

pytestmark = pytest.mark.integration
PLAN = {
    "output": 2,
    "version": 1,
    "required_text": "Reserve",
    "forbidden_text": "obsolete",
    "word_limit": 5,
    "hours": 4,
    "review_mode": "end",
}


@pytest.fixture
async def run(work, db):
    store, world = work
    config = AppConfig()
    config.continuity_ceiling = "delegation"
    config.proactive.enabled = True
    config.proactive.skills = ["draft_review"]
    counters = DailyCounters(db)
    store.config = config
    key = uuid4()
    await store.change(key, start("Budget"))
    await store.change(key, change("add_output", 1, title="Memo", draft="Reserve ten units"))

    def worker():
        fresh = WorkStore(store.access, enabled=True, config=config, endpoints=store.endpoints)
        return ProactiveWorker(
            store=_make_store(db),
            budget=Budget(counters, config.proactive),
            config=config,
            events=SimpleNamespace(access=store.access),
            work=fresh,
        )

    async def item():
        return (await store.inspect(key=key))["items"][0]

    async def edit(action, **fields):
        return await store.change(key, change(action, (await item())["revision"], **fields))

    return SimpleNamespace(
        store=store,
        world=world,
        config=config,
        counters=counters,
        key=key,
        worker=worker,
        item=item,
        edit=edit,
    )


async def test_proposal_is_not_permission_and_restart_resumes_only_confirmed_progress(run, db):
    await run.edit("propose_checks", **PLAN)
    assert await run.worker().cycle() == 0
    await run.edit("delegate", **PLAN)
    assert await run.worker().cycle() == 1
    await run.edit("pause")
    assert await run.worker().cycle() == 0
    await run.edit("resume")
    assert await run.worker().cycle() == 0
    await run.edit("continue_checks")
    assert await run.worker().cycle() == 1
    assert await run.worker().cycle() == 1
    assert await run.worker().cycle() == 0
    item = await run.item()
    assert item["status"] == "active" and not item["progress"]
    assert len(item["delegation"]["results"]) == 3
    assert "3 words" in str(item["delegation"])
    assert await run.counters.value(today(), "tasks") == 3
    assert not await db.fetchval("SELECT count(*) FROM pending_approvals")
    assert not await db.fetchval("SELECT count(*) FROM deliveries")


@pytest.mark.parametrize(
    "boundary", ["before_claim", "after_claim", "reserved", "dispatched", "receipt", "checkpoint"]
)
async def test_lost_process_rolls_back_local_step_and_reservation(run, db, monkeypatch, boundary):
    from aether.proactive import delegation
    from aether.skills.draft_review import DraftReviewSkill

    await run.edit("delegate", **dict(PLAN, review_mode="each"))
    owner, method = {
        "before_claim": (delegation, "claim_delegated"),
        "after_claim": (delegation, "claim_delegated"),
        "reserved": (Budget, "reserve_task"),
        "dispatched": (DraftReviewSkill, "run"),
        "receipt": (delegation, "execute"),
        "checkpoint": (delegation, "write_work"),
    }[boundary]
    original = getattr(owner, method)

    async def crash(*a, **kw):
        if boundary != "before_claim":
            await original(*a, **kw)
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(owner, method, crash)
        with pytest.raises(asyncio.CancelledError):
            await run.worker().cycle()
    assert await run.counters.value(today(), "tasks") == 0
    assert (await run.item())["revision"] == 3
    # Simultaneous restarts. A missing acknowledgment of a committed local
    # checkpoint cannot trigger a second dispatch or charge.
    assert sum(await asyncio.gather(*(run.worker().cycle() for _ in range(4)))) == 1
    assert await run.worker().cycle() == 0
    item = await run.item()
    assert item["revision"] == 4 and "continue_checks" in item["actions"]
    assert len(item["delegation"]["results"]) == 1
    assert await run.counters.value(today(), "tasks") == 1
    assert not await db.fetchval("SELECT count(*) FROM proactive_tasks")


@pytest.mark.parametrize("action", ["pause", "cancel", "redirect", "stop_checks"])
@pytest.mark.parametrize("when", ["before", "during", "after"])
async def test_owner_control_wins_over_worker_checkpoint(run, monkeypatch, action, when):
    from aether.skills.draft_review import DraftReviewSkill

    await run.edit("delegate", **PLAN)
    edit = change(action, 3, **({"objective": "New goal"} if action == "redirect" else {}))
    entered = asyncio.Event()
    release = asyncio.Event()
    original = DraftReviewSkill.run

    async def delayed(*args):
        entered.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(DraftReviewSkill, "run", delayed)
    if when == "during":
        cycle = asyncio.create_task(run.worker().cycle())
        await asyncio.wait_for(entered.wait(), 5)
        owner = asyncio.create_task(run.store.change(run.key, edit))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(owner, cycle)
    else:
        release.set()
        if when == "after":
            assert await run.worker().cycle() == 1
        await run.store.change(run.key, edit)
    assert await run.worker().cycle() == 0
    item = await run.item()
    expected = int(when != "before")
    assert len(item["delegation"]["results"]) == expected
    assert await run.counters.value(today(), "tasks") == expected
    if action == "redirect":
        assert item["objective"] == "New goal"


@pytest.mark.parametrize(
    ("result", "message"),
    [
        ({}, "No measurement"),
        ({"refused": True}, "Permission"),
        ({"failed": True}, "failed"),
        ({"approval_id": 123}, "decision"),
        ({"unresolved": "partial"}, "partial"),
        ({"unresolved": "expired"}, "time limit"),
        ({"unresolved": "blocked"}, "unavailable"),
        ({"unresolved": "done"}, "could not be verified"),
        ({"measurement": ("wrong step", 1)}, "could not be verified"),
        ({"measurement": ("same", 8)}, "could not be verified"),
        (None, "failed"),
    ],
)
async def test_narration_is_not_a_receipt(run, db, monkeypatch, result, message):
    from aether.proactive import RunOutcome
    from aether.skills.draft_review import DraftReviewSkill

    async def broken(self, task, workbench, executor, notify=None):
        assert workbench is executor is notify is None
        if result is None:
            raise TimeoutError("private marker")
        data = result.copy()
        if data.get("measurement") == ("same", 8):
            data["measurement"] = (task.opportunity_key, 8)
        return RunOutcome("Everything is done! private marker", **data)

    monkeypatch.setattr(DraftReviewSkill, "run", broken)
    await run.edit("delegate", **PLAN)
    assert await run.worker().cycle() == 1
    assert await run.worker().cycle() == 0
    item = await run.item()
    assert message in item["delegation"]["plain"]
    assert not item["delegation"]["results"] and not item["progress"]
    assert "private marker" not in str(item)
    assert not await db.fetchval("SELECT count(*) FROM pending_approvals")
    assert await run.counters.value(today(), "tasks") == 1


async def test_competing_workers_cannot_exceed_cap_or_restart_old_grant(run, db):
    from aether.scope import AccessChanged

    run.config.proactive.max_tasks_per_day = 1
    await run.edit("delegate", **PLAN)
    raw = await db.fetchrow("SELECT * FROM work_items")
    assert raw["delegated"] and b"obsolete" not in raw["body_enc"]
    assert sum(await asyncio.gather(*(run.worker().cycle() for _ in range(8)))) == 1
    assert "daily worker capacity" in (await run.item())["delegation"]["plain"]
    await run.edit("stop_checks")
    await run.edit("delegate", **dict(PLAN, required_text="reserve"))
    with pytest.raises(AccessChanged):
        await run.store.change(run.key, change("stop_checks", 3))
    run.config.proactive.max_tasks_per_day = 3
    assert await run.worker().cycle() == 1
    assert await run.worker().cycle() == 0
    assert "did not meet" in (await run.item())["delegation"]["plain"]
    assert await run.counters.value(today(), "tasks") == 2
    assert await run.counters.value(today(), "tokens") == 0
    assert await run.counters.value(today(), "sandbox_seconds") == 0


@pytest.mark.parametrize(
    "reason",
    [
        "expired",
        "off",
        "disabled",
        "removed",
        "access",
        "changed",
        "forget",
        "pause",
        "skill",
        "private",
    ],
)
async def test_recheck_before_execution_and_erasure(run, db, reason, monkeypatch):
    from aether.memory import delegation
    from aether.memory.access import LEGACY

    await run.edit("delegate", **PLAN)
    if reason == "expired":
        monkeypatch.setattr(delegation, "time", SimpleNamespace(time=lambda: 10**12))
    elif reason == "disabled":
        run.config.proactive.enabled = False
    elif reason == "off":
        run.config.continuity_ceiling = "off"
    elif reason == "skill":
        run.config.proactive.skills = []
    elif reason == "removed":
        await run.edit("remove_output", output=2)
        assert "obsolete" not in str(await run.item())
    elif reason == "access":
        await run.store.access.invalidate()
    elif reason == "private":
        async with run.store.access.change(LEGACY.model_copy(update={"private": True})):
            pass
    elif reason == "changed":
        await run.edit("revise_output", output=2, version=1, draft="Replacement")
    else:
        await run.edit(reason)
    assert await run.worker().cycle() == 0
    assert await run.counters.value(today(), "tasks") == 0
    if reason == "forget":
        assert not await db.fetchval("SELECT count(*) FROM work_items")
    if reason in ("private", "access", "off", "disabled", "skill"):
        item = await run.item()
        assert "obsolete" not in str(item)
        await run.store.change(
            run.key,
            change("cancel", item["revision"]).model_copy(
                update={"access_revision": (await run.store.access.read())[0]}
            ),
        )
        assert not await db.fetchval("SELECT delegated FROM work_items")


async def test_authenticated_bound_review_and_limits(run):
    from test_api_routes import _app, _client
    from test_memory_access import AUTH

    app = _app(memory_control=run.world.control)
    app.state.work = run.store
    url = f"/api/work/{run.key}"
    async with _client(app) as client:

        async def post(**overrides):
            return await client.post(
                url,
                json={
                    **PLAN,
                    "action": "delegate",
                    "revision": 2,
                    "access_revision": 1,
                    **overrides,
                },
            )

        assert (await post()).status_code == 401
        client.headers.update(AUTH)
        for args in [
            {"review_mode": ""},
            {"word_limit": False},
            {"hours": 73},
            {"hours": 0},
            {"forbidden_text": "Res"},
            {"required_text": "password: synthetic-marker"},
            {"version": 0},
            {"version": 2},
            {"output": 999},
            {"required_text": "", "word_limit": 0, "forbidden_text": ""},
            {"steps": "send mail"},
            {"kind": "artifact", "reference": 4},
        ]:
            assert (await post(**args)).status_code in (400, 409, 422), args
        run.config.continuity_ceiling = "handoff"
        assert (await post()).status_code == 409
        run.config.continuity_ceiling = "delegation"
        results = await asyncio.gather(post(hours=72), post(hours=72))
        assert sorted(r.status_code for r in results) == [200, 409]
        page = await client.get(url)
        assert page.headers["cache-control"] == "no-store"
        plan = page.json()["items"][0]["delegation"]
        assert plan["target"] == dict(PLAN, hours=72) and "Reserve ten units" not in page.text


async def test_chat_proposal_is_reviewed_but_cannot_start_work(run, db):
    from test_authz_approvals import _make_approvals
    from test_memory_access import _chat
    from test_work import SCOPE

    from aether.agent.tools import register_native_tools
    from aether.llm.types import ToolCall
    from aether.memory.access import at_revision
    from aether.origin import owner_message, use_origin
    from aether.scope import AccessChanged, use_scope

    kit = _chat(run.world, db, None)
    loop = kit.loop
    loop._config.continuity_ceiling = "delegation"
    loop._approvals = await _make_approvals(db)
    store = run.store
    store.endpoints = lambda: {"telegram": (SCOPE, "original")}
    key = uuid4()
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
        await store.change(
            key, change("add_output", 1, title="Report", draft="Reserve ten units"), home=SCOPE.key
        )
        with pytest.raises(AccessChanged):
            await store.change(key, change("delegate", 2, **PLAN), home=SCOPE.key)
    with (
        at_revision(1),
        use_scope(SCOPE),
        use_origin(owner_message({"message_ids": ["a"], "senders": [{"surface": "telegram"}]})),
    ):
        args = dict(
            PLAN, work_id=str(key), current_title="Brief", revision=2, action="propose_checks"
        )
        trace = []
        result = await loop._execute(ToolCall("suggest", "work__change", args), trace=trace)
        assert result.status == "pending", result.content
        assert "obsolete" not in str(trace)
        pending = await loop._approvals.get(result.pending_ref)
        assert pending.review["fields"]["output"] == "Report"
    await loop.decide(result.pending_ref, "approve")
    assert "Proposed checks" in str(await store.inspect(key=key))
    assert await run.worker().cycle() == 0
    await store.change(key, change("delegate", 3, **PLAN))
    assert await run.worker().cycle() == 1
    with (
        at_revision(1),
        use_scope(SCOPE),
        use_origin(owner_message({"message_ids": ["b"], "senders": [{"surface": "telegram"}]})),
    ):
        read = await loop._execute(ToolCall("read", "work__inspect", {}), trace=[])
        assert "1 of 3 checks verified" in read.content and "Reserve ten units" not in read.content
    store.endpoints = lambda: {"telegram": (SCOPE, "replacement")}
    assert await run.worker().cycle() == 0
    assert "obsolete" not in str(await store.inspect(key=key))
    assert await run.counters.value(today(), "tasks") == 1


@pytest.mark.parametrize(
    "text", ["東京", "entrée", "Å", "two words", "a,b", "ß", "Name", "34.5", "x/y", "two\twords"]
)
async def test_verified_completion_matches_selected_input(run, text):
    await run.edit("revise_output", output=2, version=1, draft=f"{text} and {text}")
    words = 2 * len(text.split()) + 1
    await run.edit("delegate", **dict(PLAN, version=2, required_text=text, word_limit=words))
    for _ in range(3):
        assert await run.worker().cycle() == 1
    item = await run.item()
    assert item["delegation"]["results"] == [
        "Required text: 2 matches.",
        "Excluded text: 0 matches.",
        f"{words} words, limit {words}.",
    ]
    assert "All checks passed" in item["delegation"]["plain"] and item["status"] == "active"
    assert await run.worker().cycle() == 0


async def test_stop_worker_after_reservation_or_during_run(run, monkeypatch):
    from aether.scope import AccessChanged
    from aether.skills.draft_review import DraftReviewSkill

    await run.edit("delegate", **PLAN)
    original = Budget.reserve_task

    async def stop(*args):
        ok = await original(*args)
        run.config.proactive.enabled = False
        return ok

    with monkeypatch.context() as patch:
        patch.setattr(Budget, "reserve_task", stop)
        with pytest.raises(AccessChanged):
            await run.worker().cycle()
    assert await run.counters.value(today(), "tasks") == 0
    run.config.proactive.enabled = True
    execute = DraftReviewSkill.run

    async def stop_after_dispatch(*args):
        result = await execute(*args)
        run.config.proactive.enabled = False
        return result

    monkeypatch.setattr(DraftReviewSkill, "run", stop_after_dispatch)
    assert await run.worker().cycle() == 1
    run.config.proactive.enabled = True
    assert await run.worker().cycle() == 0
    assert not (await run.item())["delegation"]["results"]
    assert await run.counters.value(today(), "tasks") == 1


async def test_recovered_task_and_check_share_one_daily_limit(run):
    from test_proactive_worker import FakeSkill

    from aether.memory.access import at_revision

    worker = run.worker()
    skill = FakeSkill()
    worker._skills.append(skill)
    run.config.proactive.skills.append(skill.name)
    run.config.proactive.max_tasks_per_day = 1
    with at_revision(1):
        await worker._store.claim(
            skill=skill.name, key="ordinary", label="Review", opportunity={}, day=today()
        )
    await run.edit("delegate", **PLAN)
    assert await worker.cycle() == 1
    assert len(skill.run_calls) == 1
    assert await run.counters.value(today(), "tasks") == 1
    assert (await run.item())["delegation"]["results"] == []
    run.config.proactive.max_tasks_per_day = 2
    assert await worker.cycle() == 1
    assert await run.counters.value(today(), "tasks") == 2
    assert len((await run.item())["delegation"]["results"]) == 1


async def test_new_process_resumes_sealed_plan_at_next_check(db):
    import sys

    from aether.memory.access import LEGACY
    from aether.memory.crypto import Cipher, generate_key_b64
    from aether.memory.storage import MemoryAccess

    secret = generate_key_b64()
    access = MemoryAccess(db, Cipher.from_b64(secret))
    async with access.change(LEGACY.model_copy(update={"continuity": "delegation"})):
        pass
    config = AppConfig()
    config.continuity_ceiling = "delegation"
    config.proactive.enabled = True
    config.proactive.skills = ["draft_review"]
    store = WorkStore(access, enabled=True, config=config)
    key = uuid4()
    await store.change(key, start("Restart"))
    await store.change(key, change("add_output", 1, title="Brief", draft="Reserve ten units"))
    await store.change(key, change("delegate", 2, **PLAN))
    script = """
import asyncio, os, sys
from types import SimpleNamespace
from aether.authz.audit import AuditLog
from aether.config import AppConfig
from aether.counters import DailyCounters
from aether.memory.crypto import Cipher
from aether.memory.db import create_pool
from aether.memory.storage import MemoryAccess
from aether.memory.work import WorkStore
from aether.proactive import Budget, ProactiveStore, ProactiveWorker

async def cycle():
    pool = await create_pool(os.environ['AETHER_TEST_DATABASE_URL'])
    cipher = Cipher.from_b64(sys.stdin.read())
    access = MemoryAccess(pool, cipher)
    config = AppConfig()
    config.continuity_ceiling = 'delegation'
    config.proactive.enabled = True
    config.proactive.skills = ['draft_review']
    worker = ProactiveWorker(store=ProactiveStore(pool,cipher,AuditLog(pool)),
        events=SimpleNamespace(access=access), config=config,
        budget=Budget(DailyCounters(pool),config.proactive),
        work=WorkStore(access,enabled=True,config=config))
    assert await worker.cycle() == 1
    await pool.close()
asyncio.run(cycle())
"""
    for count in (1, 2):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, stdin=asyncio.subprocess.PIPE
        )
        await process.communicate(secret.encode())
        assert process.returncode == 0
        plan = (await store.inspect(key=key))["items"][0]["delegation"]
        assert plan["results"] == ["Required text: 1 matches.", "Excluded text: 0 matches."][:count]
        assert await DailyCounters(db).value(today(), "tasks") == count
