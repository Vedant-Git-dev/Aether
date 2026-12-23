"""Private review, explicit reminders and delivery under the same synthetic clock."""

import asyncio
import contextvars
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from continuity_replay import replay
from fakes import FakeProvider, FakeSurfaceConnector
from test_agent_loop import OneReminderPath
from test_api_routes import _app, _client
from test_delegation import PLAN
from test_eval_continuity import CASES
from test_memory_access import AUTH, _chat
from test_memory_control import _ingest
from test_skills import _task
from test_typed_outcomes import _notify
from test_work import change, start
from test_work import work as work

from aether.alerts.engine import AlertEngine
from aether.alerts.notifications import AlertNotifications
from aether.alerts.spec import AlertSpec
from aether.alerts.store import AlertStore
from aether.counters import DailyCounters, today
from aether.memory.access import LEGACY
from aether.memory.crypto import Cipher, CryptoError
from aether.memory.storage import MemoryAccess, schema_violations
from aether.memory.work import WorkStore
from aether.origin import owner_message
from aether.proactive import Budget, ProactiveStore, ProactiveWorker
from aether.proactive.attention import Attention, ReviewChange
from aether.scope import AccessChanged
from aether.skills.followups import FollowupsSkill

pytestmark = pytest.mark.integration
ZONE = ZoneInfo("America/New_York")
URL = "/api/work/review"


@pytest.fixture
async def scene(work, db, monkeypatch):
    store, world = work
    provider = FakeProvider([])
    kit = _chat(world, db, provider)
    loop = kit.loop
    surfaces = loop._surfaces
    kit.connector.approval_destination = [1, "1"]
    kit.connector.handoff_session = "test-session"
    other = FakeSurfaceConnector("discord")
    other.approval_destination = [1, 1]
    other.handoff_session = "different"
    surfaces.add_connectors([other])
    config = store.config = loop._config
    config.messaging.discord.owner_id = 1
    config.memory.default_timezone = ZONE.key
    config.agent.quiet_hours = "22:00-08:00"
    config.continuity_ceiling = "delegation"
    config.proactive.enabled = True
    config.proactive.skills = ["draft_review"]
    config.proactive.max_tasks_per_day = 80
    store.endpoints = surfaces.handoff_endpoints
    world.events.access = store.access
    s = SimpleNamespace(
        kit=kit,
        provider=provider,
        other=other,
        config=config,
        store=store,
        world=world,
        surfaces=surfaces,
        sent=kit.connector.sent,
        now=datetime(2026, 10, 29, 9, tzinfo=ZONE),
    )
    monkeypatch.setattr(
        "aether.memory.delegation.time", SimpleNamespace(time=lambda: s.now.timestamp())
    )
    s.sources = {"gmail"}
    s.service = Attention(
        store, surfaces.send_to_user, connected=lambda: s.sources, clock=lambda: s.now
    )
    s.app = _app(memory_control=world.control)
    s.app.state.attention = s.service
    s.counters = DailyCounters(db)
    s.worker = ProactiveWorker(
        store=ProactiveStore(db, store.cipher, world.audit),
        budget=Budget(s.counters, config.proactive),
        config=config,
        work=store,
        events=world.events,
        attention=s.service,
    )

    async def act(action, **fields):
        page = await s.service.review()
        return await s.service.review(
            ReviewChange(action=action, version=page["version"], **fields)
        )

    async def enable(daily=True, interrupt=True):
        page = await act("observe")
        target = next(
            d["target"] for d in page["destinations"] if d["plain"].startswith("Telegram")
        )
        return await act("adjust", target=target, daily=daily, interrupt=interrupt)

    async def wait(name="private marker"):
        key = uuid4()
        await store.change(key, start(name))
        await store.change(key, change("wait", 1, note="Need an answer"))
        return key

    async def delegate():
        key = uuid4()
        await store.change(key, start("Private check"))
        await store.change(key, change("add_output", 1, title="File", draft="Reserve ten units"))
        await store.change(key, change("delegate", 2, **{**PLAN, "review_mode": "each"}))
        return key

    s.act = act
    s.enable = enable
    s.wait = wait
    s.delegate = delegate
    return s


async def test_seven_days_of_briefs_and_blocked_checks_across_clock_change(scene, db):
    s = scene
    base = s.now
    await s.enable()
    reminders = []

    async def explicit(text, **kwargs):
        reminders.append(text)
        return {"telegram": str(len(reminders))}

    engine = AlertEngine(
        config=s.config,
        store=AlertStore(db, s.store.cipher, s.world.audit),
        notifications=AlertNotifications(db, s.store.cipher),
        clock=lambda: s.now.astimezone(UTC),
        timezone=ZONE.key,
    )
    engine.attach_notify(explicit)
    # Two review opportunities per day. One ordinary update goes in the brief;
    # a later review point must not wait for tomorrow. No polling model calls.
    for day in range(7):
        s.now = (base + timedelta(days=day)).replace(hour=1, fold=day == 3)
        for hour in (9, 11):
            await engine.create(
                AlertSpec(
                    title=f"Requested {day} at {hour}",
                    kind="reminder",
                    remind_at=s.now.replace(hour=hour).isoformat(),
                ),
                owner_message(),
            )
        assert await engine.tick() == 0
        await s.wait(f"Private {day}")
        await s.worker.cycle()
        assert len(s.sent) == day * 2
        s.now = s.now.replace(hour=8)
        await s.worker.cycle()
        assert len(s.sent) == day * 2
        s.now = s.now.replace(hour=9)
        await asyncio.gather(s.worker.cycle(), s.worker.cycle())
        assert await engine.tick() == 1 and await engine.tick() == 0
        assert reminders[-1] == f"Reminder: Requested {day} at 9"
        assert len(s.sent) == day * 2 + 1 and "daily brief" in s.sent[-1]
        brief = [i for i in (await s.service.review())["items"] if i["brief"]]
        assert [i["title"] for i in brief] == [f"Private {day}"]
        await s.act("seen", target=brief[0]["target"])
        s.now = s.now.replace(hour=11)
        key = await s.delegate()
        assert await s.worker.cycle() == 1
        await s.worker.cycle()
        assert await engine.tick() == 1 and await engine.tick() == 0
        assert reminders[-1] == f"Reminder: Requested {day} at 11"
        assert len(s.sent) == day * 2 + 2 and "decision" in s.sent[-1]
        assert (await s.service.review())["items"][0]["notified"]
        await s.store.change(key, change("stop_checks", 4))
        assert await s.counters.value(today(s.now), "notifications") == 2
    assert len(reminders) == len(set(reminders)) == 14
    assert base.utcoffset() != s.now.utcoffset()
    assert not s.provider.calls and not s.other.sent and "Private" not in str(s.sent)
    assert not await db.fetchval("SELECT count(*) FROM deliveries")
    assert not await db.fetchval("SELECT count(*) FROM held_notes")
    assert not await db.fetchval("SELECT count(*) FROM chat_messages")
    await s.act("off")
    await s.wait()
    s.now += timedelta(days=1)
    await s.worker.cycle()
    assert len(s.sent) == 14 and not (await s.service.review())["items"]
    assert not await db.fetchval("SELECT attention_enc FROM memory_access")


async def test_observation_feedback_backoff_and_recovery(scene):
    s = scene
    await s.wait()
    assert not (await s.service.review())["items"]
    page = await s.act("observe")
    await s.worker.cycle()
    assert not s.sent
    target = page["items"][0]["target"]
    assert not (await s.act("snooze", target=target))["items"]
    await s.act("adjust", daily=True, target=page["destinations"][0]["target"])
    await s.worker.cycle()
    assert not s.sent
    s.now += timedelta(hours=1)
    await s.act("dismiss", target=target)
    await s.wait()
    await s.act("dismiss", target=(await s.service.review())["items"][0]["target"])
    await s.wait()
    await s.worker.cycle()
    assert not s.sent
    kind = (await s.service.review())["kinds"][-1]
    assert kind["muted"] and kind["dismissed"] == 2 and kind["snoozed"] == 1
    await s.act("restore", target="update")
    await s.worker.cycle()
    assert len(s.sent) == 1
    assert (await s.service.review())["kinds"][-1]["sent"] == 1


@pytest.mark.parametrize(
    "reason", ["pause", "access", "endpoint", "off", "cancel", "quiet", "budget", "ceiling"]
)
async def test_recheck_at_release_and_after_reservation(scene, reason):
    s = scene
    await s.enable()
    key = await s.wait()

    async def revoke():
        if reason == "pause":
            s.config.proactive.enabled = False
        if reason == "access":
            async with s.store.access.change(LEGACY.model_copy(update={"private": True})):
                pass
        if reason == "endpoint":
            s.kit.connector.handoff_session = "replacement"
        if reason == "off":
            await s.act("off")
        if reason == "cancel":
            await s.store.change(key, change("cancel", 2))
        if reason == "quiet":
            s.config.agent.quiet_hours = "00:00-00:00"
        if reason == "budget":
            s.config.proactive.notify_daily_cap = 0
        if reason == "ceiling":
            s.config.continuity_ceiling = "handoff"

    async def before_send(*args, **kwargs):
        await asyncio.create_task(revoke(), context=contextvars.Context())
        return await s.surfaces.send_to_user(*args, **kwargs)

    if reason == "budget":
        await revoke()
    s.service.send = before_send
    await s.worker.cycle()
    await s.worker.cycle()
    assert not s.sent and not s.other.sent
    if reason in ("off", "cancel", "access", "pause", "ceiling"):
        assert not (await s.service.review())["items"]


@pytest.mark.parametrize("loss", ["before", "after", "empty"])
async def test_no_retry_of_an_uncertain_notice_after_reconstruction(scene, loss):
    s = scene
    await s.enable()
    await s.wait()

    async def lose(*args, **kwargs):
        if loss == "empty":
            return {}
        if loss == "after":
            await s.surfaces.send_to_user(*args, **kwargs)
        raise asyncio.CancelledError

    s.service.send = lose
    if loss == "empty":
        await s.worker.cycle()
    else:
        with pytest.raises(asyncio.CancelledError):
            await s.worker.cycle()
    fresh = Attention(
        s.store,
        s.surfaces.send_to_user,
        connected=lambda: s.sources,
        clock=lambda: s.now + timedelta(days=1),
    )
    await fresh.tick()
    item = (await fresh.review())["items"][0]
    assert item["uncertain"] and not item["notified"] and len(s.sent) == int(loss == "after")


async def test_queue_permissions_conflict_and_source_revalidation(scene, db):
    s = scene
    async with _client(s.app) as client:
        assert (await client.get(URL)).status_code == 401
        assert (
            await client.post(URL, json={"action": "observe", "version": "1:"})
        ).status_code == 401
        page = await client.get(URL, headers=AUTH)
        assert page.headers["cache-control"] == "no-store"
        body = {"action": "observe", "version": page.json()["version"]}
        assert (await client.post(URL, headers=AUTH, json=body)).status_code == 200
        assert (await client.post(URL, headers=AUTH, json=body)).status_code == 409
        assert (await client.post(URL, headers=AUTH, json={**body, "hour": 24})).status_code == 422
        with pytest.raises(AccessChanged):
            await s.act("adjust", daily=True, target="telegram")
    key = uuid4()
    await s.store.change(key, start("Only here"))
    event = await _ingest(s.world)
    promise = await s.world.commitments.add(kind="promise", text="marker", source_event_id=event)
    await s.store.change(key, change("link", 1, kind="commitment", reference=promise.id))
    page = await s.service.review()
    assert page["items"][0]["plain"] == "marker"
    await s.act("adjust", target=page["destinations"][0]["target"], daily=True)
    s.now = s.now.replace(hour=23)
    await s.worker.cycle()
    assert not s.sent
    await s.world.commitments.resolve(promise.id)
    s.now += timedelta(hours=10)
    await s.worker.cycle()
    assert not s.sent and not (await s.service.review())["items"]


async def test_real_alert_retry_and_explicit_reminder_are_independent(scene, db):
    s = scene
    await s.enable()
    cipher = s.store.cipher
    store = AlertStore(db, cipher, s.world.audit)
    engine = AlertEngine(
        config=s.config,
        store=store,
        notifications=AlertNotifications(db, cipher),
        clock=lambda: s.now.astimezone(UTC),
        timezone=ZONE.key,
    )
    await engine.create(
        AlertSpec(
            title="Requested", kind="reminder", remind_at=(s.now + timedelta(hours=1)).isoformat()
        ),
        owner_message(),
    )
    await store.create(
        spec=AlertSpec(title="Mail", scope="gmail", contains="report"), origin=owner_message()
    )
    await engine.refresh()
    sent = []
    attempts = []

    async def notify(text, **kwargs):
        attempts.append(text)
        if len(attempts) == 1:
            return {}
        sent.append(text)
        return {"telegram": "landed"}

    engine.attach_notify(notify)
    result = await s.world.events.ingest(
        source="gmail",
        kind="mail",
        payload={"subject": "report"},
        dedup_key="overlap",
        occurred_at=s.now,
    )
    event = await s.world.events.get(result.event_id)
    assert await engine.evaluate_event(event)
    promise = await s.world.commitments.add(kind="promise", source_event_id=event.id, text="report")
    key = uuid4()
    await s.store.change(key, start("Check"))
    await s.store.change(key, change("link", 1, kind="commitment", reference=promise.id))
    assert await engine.tick() == 0
    await s.worker.cycle()
    assert not s.sent and len(attempts) == 1
    # Even outside review, a worker finding about the identical source
    # cannot compete with the alert that's waiting to retry.
    await s.act("off")
    task = _task({"event_id": event.id, "promise": "I'll check the report", "source": "gmail"})
    finding = await FollowupsSkill().run(task, None, None)
    s.worker._notify = s.kit.loop.note_to_user
    await s.worker._present_result(task, finding, today(s.now))
    assert not s.sent and not s.other.sent
    assert not await s.kit.loop._held_notes.pending()
    await s.enable()
    await s.act("mute", target="promise")
    s.config.proactive.enabled = False
    s.now += timedelta(hours=1)
    assert await engine.tick() == 2
    assert await engine.tick() == 0
    assert len(sent) == 2 and sent.count("Reminder: Requested") == 1
    await s.world.vectors.wait_idle()


async def test_sealed_upgrade_wrong_binding_and_rotation(db):
    migration = Path("src/aether/migrations/044_attention.sql").read_text()
    await db.execute(
        "ALTER TABLE memory_access DROP COLUMN attention_enc, DROP COLUMN attention_key_version"
    )
    await db.execute(migration.split(";")[0])
    await db.execute(migration)
    await db.execute(migration)
    assert not await schema_violations(db)
    from aether.config import AppConfig

    config = AppConfig()
    config.continuity_ceiling = "delegation"
    config.proactive.enabled = True
    access = MemoryAccess(db, Cipher(b"x" * 32))
    async with access.change(LEGACY.model_copy(update={"continuity": "delegation"})):
        pass
    service = Attention(WorkStore(access, enabled=True, config=config), None, connected=list)
    assert not (await service.review())["enabled"]
    page = await service.review(ReviewChange(action="observe", version="1:"))
    blob = await db.fetchval("SELECT attention_enc FROM memory_access")
    assert b"feedback" not in blob
    with pytest.raises(CryptoError):
        access.cipher.decrypt_json(blob, "memory_access:attention_enc:1:2")
    new = MemoryAccess(db, Cipher(b"y" * 32, key_id="new", previous={"k1": b"x" * 32}))
    fresh = Attention(WorkStore(new, enabled=True, config=config), None, connected=list)
    assert (await fresh.review()) == page
    await fresh.review(ReviewChange(action="mute", version=page["version"], target="update"))
    assert await db.fetchval("SELECT attention_key_version FROM memory_access") == "new"


@pytest.mark.parametrize(
    "name", ["unchanged", "repeated-dismissal", "quiet-release", "week-over-dst"]
)
async def test_existing_note_path(name):
    assert all(not x.failures for x in await replay(CASES[name]))


async def test_held_reminder_waits_without_generating_or_queuing_a_second_retry(scene, db):
    s = scene
    loop = s.kit.loop
    s.surfaces.remove_connector("discord")
    path = OneReminderPath()
    loop.attach_proactive_path(path)
    s.config.agent.quiet_hours = "00:00-00:00"
    s.config.agent.quiet_urgent_salience = 10
    loop.reparse_quiet_hours()
    s.provider.turns.extend([_notify("Invoice due"), _notify("Invoice due")])
    for _ in range(3):
        await loop._run_proactive_tick()
    assert not s.provider.calls and not path.settled
    assert not await loop._held_notes.pending()
    s.config.agent.quiet_hours = None
    loop.reparse_quiet_hours()
    send = s.kit.connector.send_to_user

    async def failed(*args, **kwargs):
        raise ConnectionError

    s.kit.connector.send_to_user = failed
    await loop._run_proactive_tick()
    assert path.settled == [False]
    assert not await db.fetchval("SELECT count(*) FROM deliveries")
    s.kit.connector.send_to_user = send
    await loop._run_proactive_tick()
    assert s.sent == ["Invoice due"] and path.settled == [False, True]


async def test_disconnect_while_brief_is_waiting_removes_source_and_counts(scene):
    s = scene
    await s.enable()
    key = uuid4()
    await s.store.change(key, start("Linked project"))
    event = await _ingest(s.world)
    for i in range(2):
        promise = await s.world.commitments.add(
            kind="promise",
            text="confidential marker",
            source_event_id=event,
            due_at=s.now + timedelta(minutes=10) if i else None,
        )
        await s.store.change(key, change("link", i + 1, kind="commitment", reference=promise.id))
    items = (await s.service.review())["items"]
    assert len(items) == 2 and items[0]["queue_only"] and not items[1]["queue_only"]

    async def disconnect(*args, **kw):
        s.sources.clear()
        return await s.surfaces.send_to_user(*args, **kw)

    s.service.send = disconnect
    await s.worker.cycle()
    assert not s.sent and not (await s.service.review())["items"]


async def test_daily_cap_and_expiring_check_when_task_slots_exhausted(scene):
    s = scene
    await s.enable(daily=False)
    await s.delegate()
    s.config.proactive.max_tasks_per_day = 0
    assert not await s.worker.cycle()
    assert not s.sent
    s.now += timedelta(hours=3)
    s.config.proactive.notify_daily_cap = 1
    await asyncio.gather(*(s.worker.cycle() for _ in range(3)))
    assert len(s.sent) == 1 and "time limit" in s.sent[0]
    assert await s.counters.value(today(s.now), "notifications") == 1
    s.now += timedelta(hours=1)
    assert not (await s.service.review())["items"]
    assert not await s.worker.cycle() and len(s.sent) == 1


async def test_held_duplicate_and_racing_note_requests_land_once_per_destination(scene):
    s = scene
    loop = s.kit.loop
    s.config.agent.quiet_hours = "00:00-00:00"
    loop.reparse_quiet_hours()
    for _ in range(2):
        await loop.note_to_user("One update", channel="telegram")
    s.config.agent.quiet_hours = None
    loop.reparse_quiet_hours()
    await loop.flush_held()
    await loop.note_to_user("One update", channel="telegram")
    assert s.sent == ["While it was quiet:\n\nOne update"] and not s.other.sent
    await asyncio.gather(
        *(loop.note_to_user("Another update", channel="telegram") for _ in range(3))
    )
    assert s.sent.count("Another update") == 1
    await loop.note_to_user("Another update", channel="discord")
    assert s.other.sent == ["Another update"]


async def test_bounded_notice_history_and_stop_at_capacity(scene, db):
    from aether.memory.storage import attention_state, save_attention
    from aether.proactive.attention import MAX_MARKS

    s = scene
    await s.enable()
    for i in range(32):
        await s.wait(f"Waiting {i}")
    async with db.acquire() as conn, conn.transaction():
        rev, _ = await s.store.access.read(conn)
        state = await attention_state(conn, s.store.cipher, rev)
        state["marks"] = {
            f"{i:064x}": {
                "notice": "sent",
                "brief": "2026-01-01",
                "until": 1234567890,
                "closed": True,
            }
            for i in range(MAX_MARKS - 1)
        }
        await save_attention(conn, s.store.cipher, rev, state)
    await s.worker.cycle()
    page = await s.service.review()
    assert page["full"] and sum(item["notified"] for item in page["items"]) == 1
    assert len(page["items"]) == 32
    size = await db.fetchval("SELECT octet_length(attention_enc) FROM memory_access")
    print("charged bytes at capacity:", size)
    assert 0 < size <= 65536
    s.now += timedelta(days=1)
    await s.worker.cycle()
    assert len(s.sent) == 1
    await s.act("off")
    assert await db.fetchval("SELECT attention_enc FROM memory_access") is None


async def test_reviewed_change_survives_rename_but_a_new_blocker_can_appear(scene):
    s = scene
    await s.enable()
    key = await s.wait()
    page = await s.service.review()
    await s.act("seen", target=page["items"][0]["target"])
    await s.store.change(key, change("rename", 2, title="Edited"))
    await s.worker.cycle()
    assert not s.sent and not (await s.service.review())["items"]
    await s.store.change(key, change("resume", 3, note="Answered"))
    await s.store.change(key, change("wait", 4, note="Second question"))
    await s.worker.cycle()
    assert (
        len(s.sent) == 1
        and (await s.service.review())["items"][0]["plain"] == "Waiting: Second question"
    )


async def test_withdrawing_delegation_stops_checks_and_notices_until_new_review(scene, db):
    s = scene
    await s.enable()
    await s.wait()
    key = await s.delegate()
    s.app.state.config = s.config
    async with _client(s.app) as client:
        client.headers.update(AUTH)
        controls = "/api/memory/controls"
        for level in ("handoff", "delegation"):
            state = (await client.get(controls)).json()
            state["preferences"]["continuity"] = level
            assert (await client.put(controls, json=state)).status_code == 200
            assert await s.worker.cycle() == 0
            assert not (await s.service.review())["enabled"]
            assert not s.sent and not s.provider.calls
            assert not await s.counters.value(today(), "tasks")
            item = (await s.store.inspect(key=key))["items"][0]
            assert item["status"] == "active" and "continue_checks" not in item["actions"]
    assert not await db.fetchval("SELECT attention_enc FROM memory_access")
