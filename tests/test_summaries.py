"""Summaries: sealed rows, in-place upsert, deterministic scheduling.

A summary is one row per (kind, period), so refreshing a thread or a day must
replace rather than duplicate. Generation is a model call behind
`memory.summaries`; the scheduler decides what is due and the store seals
what comes back.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from aether.memory.crypto import Cipher, generate_key_b64
from aether.memory.summaries import (
    DAILY,
    THREAD,
    WEEKLY,
    Summaries,
    SummaryJob,
    day_key,
    week_key,
)

NOW = datetime(2026, 11, 3, 6, 16, tzinfo=UTC)
SECRET = "AETHER-SUMMARY-CANARY-77aa"


def _store(db) -> Summaries:
    return Summaries(db, Cipher.from_b64(generate_key_b64()))


class StubSummarizer:
    def __init__(self, text: str = "the day in one line") -> None:
        self.text = text
        self.calls: list[tuple[str, str, list[str]]] = []

    async def summarize(self, kind: str, period: str, items: list[str]) -> str:
        self.calls.append((kind, period, list(items)))
        return self.text


class FakeEvents:
    def __init__(self, events: list[SimpleNamespace]) -> None:
        self.events = events

    async def recent(self, limit: int = 50) -> list[SimpleNamespace]:
        return self.events[:limit]


def _event(
    event_id: int,
    when: datetime,
    *,
    summary: str = "something happened",
    thread_id: str = "",
    noise: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=event_id,
        source="mail",
        kind="email",
        meta={},
        occurred_at=when,
        noise=noise,
        summary=summary,
        payload={"thread_id": thread_id} if thread_id else {},
    )


def test_period_keys_use_the_users_calendar() -> None:
    # 2026-11-03 06:16 UTC is 11:46 in IST, still 3 November
    assert day_key(NOW, "Asia/Kolkata") == "2026-11-03"
    assert week_key(NOW, "Asia/Kolkata").startswith("2026-W")


@pytest.mark.integration
async def test_a_summary_round_trips(db) -> None:
    summaries = _store(db)

    written = await summaries.upsert(DAILY, "2026-11-03", "the day in one line", [1, 2], now=NOW)

    assert written is not None
    found = await summaries.get(DAILY, "2026-11-03")
    assert found is not None
    assert found.text == "the day in one line"
    assert found.source_event_ids == (1, 2)


@pytest.mark.integration
async def test_the_body_is_ciphertext_at_rest(db) -> None:
    summaries = _store(db)
    await summaries.upsert(DAILY, "2026-11-03", SECRET, [1], now=NOW)

    blob = await db.fetchval("SELECT body_enc FROM summaries")
    assert isinstance(blob, bytes)
    assert SECRET.encode() not in blob
    columns = {
        row["column_name"]
        for row in await db.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'summaries'"
        )
    }
    assert not {"text", "body", "source_event_ids"} & columns


@pytest.mark.integration
async def test_upsert_replaces_one_row_per_period(db) -> None:
    summaries = _store(db)
    await summaries.upsert(DAILY, "2026-11-03", "first", [1], now=NOW)
    await summaries.upsert(DAILY, "2026-11-03", "second", [1, 2], now=NOW)

    found = await summaries.recent(DAILY)
    assert len(found) == 1
    assert found[0].text == "second"
    assert found[0].source_event_ids == (1, 2)


@pytest.mark.integration
async def test_an_empty_summary_is_not_stored(db) -> None:
    summaries = _store(db)

    assert await summaries.upsert(DAILY, "2026-11-03", "  ", [1], now=NOW) is None
    assert await summaries.upsert(DAILY, "2026-11-03", "x", [1], now=NOW) is not None
    assert await db.fetchval("SELECT COUNT(*) FROM summaries") == 1


@pytest.mark.integration
async def test_the_job_writes_one_due_daily_summary(db) -> None:
    summaries = _store(db)
    summarizer = StubSummarizer()
    yesterday = NOW - timedelta(days=1)
    job = SummaryJob(
        events=FakeEvents([_event(1, yesterday, summary="a"), _event(2, yesterday, summary="b")]),
        summaries=summaries,
        summarizer=summarizer,
        memory=SimpleNamespace(summaries=True, summary_thread_messages=10),
        clock=lambda: NOW,
    )

    written = await job.tick(NOW)

    assert written == 1
    found = await summaries.get(DAILY, day_key(yesterday))
    assert found is not None and found.text == summarizer.text
    # the second pass finds it and writes nothing
    assert await job.tick(NOW) == 0


@pytest.mark.integration
async def test_a_thread_refreshes_only_after_the_threshold(db) -> None:
    summaries = _store(db)
    summarizer = StubSummarizer()
    events = [
        _event(1, NOW, summary="first", thread_id="thread-9"),
        _event(2, NOW, summary="second", thread_id="thread-9"),
    ]
    job = SummaryJob(
        events=FakeEvents(events),
        summaries=summaries,
        summarizer=summarizer,
        memory=SimpleNamespace(summaries=True, summary_thread_messages=2),
        clock=lambda: NOW,
    )

    assert await job.tick(NOW) == 1
    found = await summaries.get(THREAD, "thread-9")
    assert found is not None and found.source_event_ids == (1, 2)
    # no new messages since: nothing to refresh
    assert await job.tick(NOW) == 0


@pytest.mark.integration
async def test_the_job_writes_the_previous_week(db) -> None:
    summaries = _store(db)
    summarizer = StubSummarizer()
    last_week = NOW - timedelta(days=7)
    job = SummaryJob(
        events=FakeEvents([_event(1, last_week, summary="a"), _event(2, last_week, summary="b")]),
        summaries=summaries,
        summarizer=summarizer,
        memory=SimpleNamespace(summaries=True, summary_thread_messages=10),
        clock=lambda: NOW,
    )

    assert await job.tick(NOW) == 1
    assert await summaries.get(WEEKLY, week_key(last_week)) is not None


@pytest.mark.integration
async def test_generation_is_off_unless_enabled(db) -> None:
    summaries = _store(db)
    summarizer = StubSummarizer()
    yesterday = NOW - timedelta(days=1)
    job = SummaryJob(
        events=FakeEvents([_event(1, yesterday), _event(2, yesterday)]),
        summaries=summaries,
        summarizer=summarizer,
        memory=SimpleNamespace(summaries=False, summary_thread_messages=10),
        clock=lambda: NOW,
    )

    assert await job.tick(NOW) == 0
    assert summarizer.calls == []


@pytest.mark.integration
async def test_refresh_keeps_sources_and_does_not_recycle_old_messages(db):
    store = _store(db)
    events = [_event(i, NOW, thread_id="t", summary=str(i)) for i in range(1, 3)]
    model = StubSummarizer()
    job = SummaryJob(
        events=FakeEvents(events),
        summaries=store,
        summarizer=model,
        memory=SimpleNamespace(summaries=True, summary_thread_messages=2),
    )
    assert await job.tick(NOW) == 1
    events.extend(_event(i, NOW, thread_id="t", summary=str(i)) for i in range(3, 5))
    assert await job.tick(NOW) == 1
    assert (await store.get(THREAD, "t")).source_event_ids == (1, 2, 3, 4)
    assert await job.tick(NOW) == 0
    assert len(model.calls) == 2


@pytest.mark.integration
async def test_reserved_synthesis_upgrade_and_concurrent_cap(db):
    import asyncio
    from pathlib import Path

    from aether.counters import DailyCounters
    from aether.memory.db import run_migrations
    from aether.memory.storage import schema_violations

    migration = Path("src/aether/migrations/042_reviewed_methods.sql").read_text()
    counters = DailyCounters(db)
    await counters.bump("2026-11-03", "tasks")
    await db.execute("ALTER TABLE daily_counters DROP COLUMN summary_calls")
    await db.execute(migration)
    await db.execute(migration)
    assert not await run_migrations(db) and not await schema_violations(db)
    assert await counters.value("2026-11-03", "tasks") == 1
    assert (
        sum(
            await asyncio.gather(
                *(counters.reserve("2026-11-03", "summary_calls", 1) for _ in range(3))
            )
        )
        == 1
    )


@pytest.mark.integration
async def test_thread_digest_uses_originals_only_respects_pause_and_forgetting(db):
    from test_memory_control import _world

    from aether.counters import DailyCounters
    from aether.memory.access import LEGACY

    world = await _world(db)
    access = world.control.access
    world.events.access = access
    model = StubSummarizer()
    settings = SimpleNamespace(summaries=False, summary_thread_messages=2)
    counters = DailyCounters(db)

    def restart():
        return SummaryJob(
            events=world.events,
            summaries=world.summaries,
            summarizer=model,
            memory=settings,
            counters=counters,
            learning=True,
        )

    async def ingest(text, source="mail", **meta):
        result = await world.events.ingest(
            source=source,
            kind="mail",
            payload={"thread_id": "private thread", "text": text},
            occurred_at=NOW,
            meta=meta,
        )
        await world.vectors.wait_idle()
        return result.event_id

    await ingest("before opt in", thread_learning=True)
    world.events.learn_threads = True
    async with access.change(LEGACY.model_copy(update={"continuity": "learning"})):
        pass
    await ingest("other feed", "calendar")
    await ingest("scoped item", scope="different")
    one = await ingest("Original 001.20", summary="recursive text")
    assert not await restart().tick(NOW)
    two = await ingest("Correction: 004.00")
    assert await restart().tick(NOW) == 1
    assert not await restart().tick(NOW) and not model.calls
    (row,) = await world.summaries.recent(THREAD)
    assert (
        row.source_event_ids == (one, two)
        and row.text == "Recent changes: Correction: 004.00 · Original 001.20"
    )
    assert b"Original" not in await db.fetchval("SELECT body_enc FROM summaries")
    assert (await world.events.get(one)).payload["text"] == "Original 001.20"
    claim = next(c for c in await world.control.claims() if c["kind"] == "summary")
    assert [s["id"] for s in claim["sources"]] == [one, two]
    async with access.change(LEGACY.model_copy(update={"private": True})):
        pass
    await ingest("during pause")
    assert not await restart().tick(NOW)
    async with access.change(LEGACY.model_copy(update={"continuity": "learning"})):
        pass
    await ingest("Updated 12")
    assert not await restart().tick(NOW)
    await ingest("Updated 13")
    assert await restart().tick(NOW)
    assert "during pause" not in (await world.summaries.by_id(row.id)).text
    assert (await world.control.forget_event(one)).found
    assert not await world.summaries.by_id(row.id)
    assert await restart().tick(NOW) == 1
    (latest,) = await world.summaries.recent(THREAD)
    assert "001.20" not in latest.text
    assert (await world.control.forget_summary(latest.id)).found
    assert not await restart().tick(NOW)


@pytest.mark.integration
async def test_large_thread_rolls_forward_once_and_does_not_charge_again(db):
    from aether.counters import DailyCounters
    from aether.memory.access import LEGACY
    from aether.memory.storage import MemoryAccess

    store = _store(db)
    events = FakeEvents([_event(i, NOW, thread_id="t") for i in range(110, 0, -1)])
    for event in events.events:
        event.payload["text"] = str(event.id)
        event.meta["thread_learning"] = True
    events.access = MemoryAccess(db, store._cipher)
    async with events.access.change(LEGACY.model_copy(update={"continuity": "learning"})):
        pass
    counters = DailyCounters(db)
    await counters.bump("2026-11-03", "summary_calls", 23)
    model = StubSummarizer()
    job = SummaryJob(
        events=events,
        summaries=store,
        summarizer=model,
        memory=SimpleNamespace(summaries=True, summary_thread_messages=2),
        learning=True,
        counters=counters,
    )
    assert await job.tick(NOW) == 1
    assert not await job.tick(NOW)
    (current,) = await store.recent(THREAD)
    assert current.source_event_ids == tuple(range(31, 111))
    assert model.calls[0][-1] == [str(i) for i in current.source_event_ids]
    for i in (111, 112):
        event = _event(i, NOW, thread_id="t")
        event.payload["text"] = str(i)
        event.meta["thread_learning"] = True
        events.events.insert(0, event)
    assert await job.tick(NOW) == 1 and len(model.calls) == 1
    assert (await store.by_id(current.id)).text.startswith("Recent changes: 112")
    assert not await store.upsert(
        THREAD, current.period, "stale", expected=current.created_at, refresh=True
    )
    assert not await job.tick(NOW)


@pytest.mark.integration
async def test_interrupted_orphan_cleanup_is_bounded_and_repeatable(db):
    store = _store(db)
    for i in range(18):
        await store.upsert(THREAD, str(i), "Outdated", [i + 1])
    await store.upsert(DAILY, "untouched", "Independent")
    await store.prune_threads(0)
    assert len(await store.recent(THREAD)) == 2
    restart = Summaries(db, store._cipher)
    await restart.prune_threads(0)
    assert not await restart.recent(THREAD)
    assert await restart.prune_threads(0) == 0 and await restart.get(DAILY, "untouched")
