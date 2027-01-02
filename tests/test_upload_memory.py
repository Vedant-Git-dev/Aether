"""Owner uploads remain scoped and useful without a vector provider."""

from dataclasses import replace

import pytest
from fakes import FakeRegistry
from test_memory_control import _world

from aether.config import AppConfig
from aether.connectors.attachments import AttachmentProcessor
from aether.connectors.base import Attachment, InboundMessage
from aether.media.store import MediaStore
from aether.memory.indexes import MemoryIndex
from aether.memory.uploads import upload_context
from aether.scope import RecallScope, use_scope

pytestmark = pytest.mark.integration


async def test_stored_upload_gate_after_restart(db):
    channel = "telegram"
    world = await _world(db)
    events = world.events
    events._indexer = None
    media = MediaStore(db, events._cipher, AppConfig().media)
    processor = AttachmentProcessor(FakeRegistry(None), events, media=media)
    scope = RecallScope(channel, "me", "account", "chat", "1")
    question = InboundMessage(
        channel, "owner", "Which day for Alexandra?", "chat", message_id="later", scope=scope
    )
    with use_scope(scope):
        for key, day in [("old", "Thursday"), ("new", "Monday")]:
            item = Attachment("doc", key + ".txt", "text/plain", f"Alexandra: {day}".encode())
            message = replace(question, attachments=(item,), message_id=key, text="Schedule")
            (result,) = await processor.process(message)
            assert result.ingested.stored
            prompt = await upload_context(events, message)
            assert day in prompt
        index = MemoryIndex()
        await index.rebuild(db, events._cipher)
        events._index = index
        saved = await upload_context(events, replace(question, reply_to_id="old"))
        assert "Thursday" in saved and "Monday" not in saved
        assert channel in saved and "old.txt" in saved
        assert not await upload_context(
            events, replace(question, text="New subject, tomorrow’s weather in Berlin")
        )
        assert not await upload_context(events, replace(question, memory_revision=3))
    other = replace(scope, conversation="elsewhere")
    with use_scope(other):
        assert not await upload_context(events, replace(question, scope=other, text="find old.txt"))
    await world.control.forget_event(result.ingested.event_id)
    await index.rebuild(db, events._cipher)
    with use_scope(scope):
        assert not await upload_context(events, replace(question, reply_to_id="new"))
        assert "Thursday" in await upload_context(events, question)
        # An index rebuild is not required to invalidate an evicted original.
        await db.execute("DELETE FROM media_blobs WHERE id=(SELECT min(id) FROM media_blobs)")
        assert not await upload_context(events, replace(question, reply_to_id="old"))


async def test_telegram_file_followups_survive_a_fresh_agent_each_turn(db):
    from fakes import FakeProvider
    from test_agent_loop import _msg
    from test_memory_access import _chat
    from test_query_pipeline_loop import _pipeline

    from aether.llm.types import Turn

    world = await _world(db)
    doc = Attachment(
        "doc",
        "workshops.txt",
        "text/plain",
        b"Name | Room No.\nJamie 81051\n" + b"Session\n" * 700 + b"Taylor 82052\nCasey 83053",
    )

    async def ask(key, question, answer, attachments=()):
        provider = FakeProvider([Turn(text=answer)])
        kit = _chat(world, db, provider)
        loop = kit.loop
        loop._query_pipeline = _pipeline()
        loop._events = world.events
        loop._attachments = AttachmentProcessor(loop._providers, world.events)
        await loop.handle_inbound(replace(_msg(question), message_id=key, attachments=attachments))
        await loop._tick()
        assert len(provider.calls) == 1 and kit.connector.sent[-1] == answer
        assert not any("file_refs" in row for row in await loop._transcript.recent())
        return provider.calls[0][1][-1].text

    await ask("10", "Which room for Jamie?", "Room 81051.", (doc,))
    await ask("20", "and for taylor and casey?", "Taylor 82052 and Casey 83053.")
    for key, question in [("30", "numbers?"), ("40", "their room nos?")]:
        prompt = await ask(key, question, "Taylor 82052 and Casey 83053.")
        assert "Taylor 82052" in prompt and "Casey 83053" in prompt
        assert "latest row selection" in prompt
        assert "Jamie 81051" not in prompt
    assert "workshops.txt" not in await ask("50", "What is the weather in Madrid?", "New topic.")


async def test_implicit_fact_after_restart_with_no_filename_or_keyword_overlap(db):
    from fakes import FakeProvider
    from test_agent_loop import _msg
    from test_memory_access import _chat

    from aether.llm.types import Turn

    world = await _world(db)
    world.events._indexer = None
    media = MediaStore(db, world.events._cipher, AppConfig().media)
    processor = AttachmentProcessor(FakeRegistry(None), world.events, media=media)
    scope = RecallScope("telegram", "1", "test", "1", "1")
    with use_scope(scope):
        for n in range(20):
            data = b"Member ID: ZX-056" if n == 0 else f"Draft {n}".encode()
            item = Attachment("doc", f"scan-{n}.txt", "text/plain", data)
            message = replace(
                _msg("Save"),
                attachments=(item,),
                message_id=f"old-{n}",
                scope=scope,
                memory_revision=0,
            )
            (result,) = await processor.process(message)
            assert result.ingested.stored
    world.events._index = MemoryIndex()
    await world.events._index.rebuild(db, world.events._cipher)
    answer = FakeProvider([Turn(text="ZX-056 from scan-0.txt")])
    kit = _chat(world, db, answer)
    kit.loop._events = world.events
    kit.loop._planner = FakeProvider(
        [
            Turn(
                text='{"context":"ordinary","destination":"conversation","lookup":true,"change":"","file_queries":["member id"]}'
            )
        ]
    )
    await kit.loop.handle_inbound(
        replace(_msg("What is my membership identifier?"), message_id="new")
    )
    await kit.loop._tick()
    prompt = answer.calls[0][1][-1].text
    assert "Member ID: ZX-056" in prompt and "scan-0.txt" in prompt and "Draft" not in prompt


async def test_profile_correction_keeps_old_file_and_selects_owner_row(db):
    from test_agent_loop import _msg
    from test_introduction import chat, plan

    from aether.media.library import index_next
    from aether.memory.budget import DailyBudget

    world = await _world(db)
    events = world.events
    events._indexer = None
    media = MediaStore(db, events._cipher, AppConfig().media)
    processor = AttachmentProcessor(FakeRegistry(None), events, media=media)
    scope = RecallScope("telegram", "1", "test", "1", "1")
    text = (
        "Name | Membership No.\n"
        + "".join(f"Other Person | PR-{i}\n" for i in range(1200))
        + "Rivera Sam | ZX-056\nRivera Joan | NC-999"
    )
    with use_scope(scope):
        item = Attachment("doc", "roster.txt", "text/plain", text.encode())
        (result,) = await processor.process(
            replace(
                _msg("save"),
                attachments=(item,),
                message_id="original",
                scope=scope,
                memory_revision=0,
            )
        )
        assert result.ingested.stored
    assert await index_next(media, world.control.access, DailyBudget(None, 10**9, 1000))
    ws, kit, send = await chat(db, plan(), world=world)
    await ws.finish_bootstrap()
    kit.loop._events = events
    await send(10, "/profile Full name: Sam Rivera")
    await send(11, "/profile Language: English")
    await send(12, "whats my membership number?")
    prompt = kit.loop._providers.for_role("reasoning").calls[-1][1][-1].text
    assert "Sam Rivera" in prompt and "ZX-056" in prompt and "NC-999" not in prompt
    async with world.control.access.change(invalidate=True):
        pass
    with use_scope(scope):
        assert not await upload_context(
            events, replace(_msg("open roster.txt"), scope=scope, memory_revision=3)
        )
