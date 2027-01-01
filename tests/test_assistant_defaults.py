import asyncio

import pytest

from aether.config import AppConfig, Settings
from aether.config_store import ConfigManager, ConfigOverrides, assistant_upgrades
from aether.memory.access import LEGACY
from aether.memory.crypto import Cipher
from aether.memory.storage import MemoryAccess


def test_defaults_need_no_overrides():
    config = AppConfig()
    assert not assistant_upgrades(config, {})
    assert config.proactive.skills == [
        "followups",
        "research",
        "media",
        "preparation",
        "draft_review",
    ]


@pytest.mark.integration
async def test_upgrade_lower_settings_once(db):
    store = ConfigOverrides(db, Cipher(b"z" * 32, key_id="key"))
    access = MemoryAccess(db, store._cipher)
    private = LEGACY.model_copy(update={"private": True, "connected": False, "history": False})
    async with access.change(private):
        pass
    base = AppConfig()
    base.proactive.interval_minutes = 60
    base.memory.enrichment = base.memory.query_pipeline = False
    base.alerts.enabled = base.alerts.compose_wording = False
    base.proactive.max_tasks_per_day = 1
    base.agent.quiet_hours = "21:00-07:00"
    base.continuity_ceiling = "local"
    for path in (
        "memory.summaries",
        "memory.query_rerank",
        "proactive.enabled",
        "proactive.reminders_enabled",
    ):
        await store.upsert(path, False)
    await store.upsert("proactive.skills", ["custom", "media"])
    await store.upsert("proactive.max_tokens_per_day", 200000)
    await store.upsert("proactive.max_tasks_per_day", 7)

    async def boot():
        live = base.model_copy(deep=True)
        await store.upgrade_assistant(live)
        manager = ConfigManager(store, Settings.without_env_file(), live)
        await manager.bootstrap()
        return live, manager

    boots = await asyncio.gather(boot(), boot())
    manager = boots[0][1]
    for config, _ in boots:
        assert config.memory.enrichment and config.memory.query_pipeline
        assert config.memory.summaries and config.memory.query_rerank
        assert config.alerts.enabled and config.alerts.compose_wording
        assert config.proactive.enabled and config.proactive.reminders_enabled
        assert config.proactive.skills == [
            "custom",
            "media",
            "followups",
            "research",
            "preparation",
            "draft_review",
        ]
        assert config.proactive.max_tokens_per_day == 200000
        assert config.proactive.max_tasks_per_day is None
        assert config.proactive.interval_minutes == 60
        assert config.agent.quiet_hours == "21:00-07:00"
        assert config.continuity_ceiling == "delegation"
        assert await access.read() == (2, LEGACY.model_copy(update={"continuity": "delegation"}))

    async with access.change(private):
        pass

    await manager.set(op="set", path="proactive.enabled", value=False)
    await manager.set(op="reset", path="memory.enrichment")
    await manager.set(op="set", path="proactive.interval_minutes", value=10)
    await manager.set(op="set", path="proactive.max_tasks_per_day", value=4)
    restarted, _ = await boot()
    assert not restarted.proactive.enabled
    assert not restarted.memory.enrichment
    assert restarted.proactive.interval_minutes == 10
    assert restarted.proactive.max_tasks_per_day == 4
    assert await access.read() == (3, private)
    base.continuity_ceiling = "off"
    assert (await boot())[0].continuity_ceiling == "off"
    base.continuity_ceiling = "local"
    assert (await boot())[0].continuity_ceiling == "local"


def test_upgrade_raises_short_intervals_and_restores_daily_limits():
    config = AppConfig()
    assert config.proactive.interval_minutes == 30
    assert config.proactive.max_tasks_per_day is None
    config.proactive.interval_minutes = 5
    config.proactive.max_tokens_per_day = 0
    config.proactive.notify_daily_cap = 0
    assert assistant_upgrades(
        config, {"alerts.daily_cap": 1, "proactive.max_sandbox_minutes_per_day": 0}
    ) == {
        "proactive.interval_minutes": 30,
        "alerts.daily_cap": 12,
        "proactive.max_sandbox_minutes_per_day": 20,
        "proactive.max_tokens_per_day": 100000,
        "proactive.notify_daily_cap": 5,
    }


@pytest.mark.integration
async def test_failed_upgrade_can_retry(db):
    from aether.memory.crypto import CryptoError

    cipher = Cipher(b"z" * 32, key_id="key")
    access = MemoryAccess(db, cipher)
    async with access.change(LEGACY):
        pass
    base = AppConfig()
    base.proactive.enabled = False
    wrong = ConfigOverrides(db, Cipher(b"a" * 32, key_id="key"))
    with pytest.raises(CryptoError):
        await wrong.upgrade_assistant(base)
    assert not await db.fetchval("SELECT COUNT(*) FROM config_overrides")
    store = ConfigOverrides(db, cipher)
    await store.upgrade_assistant(base)
    assert await store.load() == {"proactive.enabled": True}
    assert (await access.read())[1].continuity == "delegation"


@pytest.mark.integration
async def test_uncapped_tasks_are_counted_and_resource_limits_still_stop_work(db):
    from aether.counters import DailyCounters, today
    from aether.proactive.budget import Budget

    config = AppConfig().proactive
    counters = DailyCounters(db)
    budget = Budget(counters, config)
    day = today()
    async with db.acquire() as conn, conn.transaction():
        for _ in range(6):
            assert await budget.reserve_task(conn, day)
    assert await counters.value(day, "tasks") == 6
    assert await budget.room(day) > 0
    await budget.charge(day, tokens=config.max_tokens_per_day)
    assert await budget.room(day) == 0
    async with db.acquire() as conn, conn.transaction():
        assert not await budget.reserve_task(conn, day)
    assert await counters.value(day, "tasks") == 6
