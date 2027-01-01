"""Private owner introductions through the real ingress, profile and inbound ledger."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from fakes import FakeProvider
from test_agent_loop import _msg
from test_memory_access import _chat
from test_memory_control import _world
from test_query_pipeline_loop import _answer

from aether.llm.types import Turn
from aether.memory.access import LEGACY
from aether.scope import AccessChanged
from aether.workspace import Workspace

pytestmark = pytest.mark.integration


def result(intent, **fields):
    return Turn(text=json.dumps(dict(intent=intent, **fields)))


def plan(setup=""):
    return Turn(
        text=json.dumps(
            {
                "destination": "conversation",
                "lookup": False,
                "context": "ordinary",
                "change": "",
                "setup": setup,
            }
        )
    )


async def chat(db, *turns, planner=None, world=None, provider=None):
    world = world or await _world(db)
    ws = Workspace(db, cipher=world.control.access.cipher)
    await ws.ensure_scaffold()
    kit = _chat(world, db, provider or FakeProvider([_answer("Task handled.")] * 6))
    kit.loop._workspace = ws
    kit.loop._planner = planner or FakeProvider(list(turns))

    async def send(number, text, **kwargs):
        before = len(kit.connector.sent)
        await kit.loop.handle_inbound(replace(_msg(text), message_id=str(number), **kwargs))
        await kit.loop._tick()
        return kit.connector.sent[before:]

    return ws, kit, send


async def test_upgrade_resume_skip_and_complete_once(db):
    world = await _world(db)
    ws, kit, send = await chat(
        db,
        result(
            "begin",
            reply="Hello, I'm Aether. Your name?",
            next="name",
            question="What name do you go by?",
        ),
        result("answer", name="Nia", reply="Nice to meet you, Nia."),
        world=world,
    )
    await ws.import_files({"BOOTSTRAP.md": "Old instructions: keep asking forever"})
    assert "keep asking" not in await ws.context_block()
    assert not any(h.file == "BOOTSTRAP.md" for h in await ws.search("keep asking"))
    greeting = (await send(1, "Good morning there"))[0]
    assert "What name do you go by?" in greeting and greeting.count("?") == 1
    assert "Nia" in (await send(2, "Please call me Nia"))[0]
    assert [e.text for e in await ws.profile()] == ["Name: Nia"]
    assert not await send(2, "Please call me Nia")
    assert "Nia" not in await ws.setup_marker()
    assert not kit.events.ingested
    assert not await db.fetchval("SELECT count(*) FROM chat_messages")
    assert all(not tools for _, _, tools in kit.loop._planner.calls)
    ws, kit, send = await chat(
        db,
        result("skip", reply="No trouble."),
        result("answer", tone="short and kind"),
        plan(),
        world=world,
    )
    assert "replies" in (await send(3, "Can we leave that one blank?"))[0]
    assert "/profile" in (await send(4, "I'd prefer short and kind"))[0]
    assert not await ws.needs_bootstrap()
    await ws.ensure_scaffold()
    assert await send(5, "Draft an invitation") == ["Task handled."]
    assert "Name: Nia" in await kit.loop._base_prompt()
    assert "Tone: short and kind" in await kit.loop._base_prompt()
    assert (await kit.loop.memory_access.read())[0] == 2


async def test_task_first_then_natural_resume_pause_and_decline(db):
    resume = "Let's get back to getting to know me"
    ws, kit, send = await chat(
        db,
        result("chat"),
        plan(),
        plan(),
        Turn(text='{"choice":1,"local":true}'),  # Revise the delivered draft.
        plan(resume),
        result("pause", reply="Of course. Good luck with the train."),
        plan(),
        Turn(text='{"choice":0,"local":false}'),  # New note, not the earlier letter.
        plan(resume),
        result("stop", reply="I won't ask again."),
        plan(),
        Turn(text='{"choice":0,"local":false}'),  # New greeting.
    )
    first = await send(1, "Help me draft a letter")
    assert first[0] == "Task handled." and len(first) == 2 and "/setup" in first[1]
    assert await send(2, "Revise it") == ["Task handled."]
    assert "call you" in (await send(3, resume))[0]
    assert await send(4, "My train is pulling in, some other time") == [
        "Of course. Good luck with the train."
    ]
    assert await send(5, "Summarize this note") == ["Task handled."]
    assert "Summarize this note" in kit.loop._planner.calls[-1][1][0].text
    assert "call you" in (await send(6, resume))[0]
    await send(7, "I'm not interested in personalizing anything")
    assert not await ws.needs_bootstrap()
    assert not await ws.profile()
    assert await send(8, "Good morning") == ["Task handled."]


async def test_confirmed_defaults_win_and_multiple_answers_are_atomic(db):
    ws, kit, send = await chat(
        db, result("answer", name="Other", focus="architecture", tone="brief")
    )
    await ws.remember("Preferred name: Jo", "profile", source="user")
    await ws.remember("Tone: loud", "profile")
    assert "most like help" in (await send(1, "/setup"))[0]
    await send(2, "My job is architecture. Please keep it brief.")
    assert {e.text for e in await ws.profile()} == {
        "Preferred name: Jo",
        "Focus: architecture",
        "Tone: brief",
    }
    assert [e.text for e in await ws.pending_profile()] == ["Tone: loud"]
    assert not await ws.needs_bootstrap()
    assert (await kit.loop.memory_access.read())[0] == 1


async def test_task_interrupts_and_no_reprompt(db):
    ws, kit, send = await chat(
        db, result("chat"), plan(), plan(), Turn(text='{"choice":1,"local":true}')
    )
    await send(1, "/setup")
    assert await send(2, "Schedule time with Alex") == ["Task handled."]
    assert await send(3, "Thanks") == ["Task handled."]
    assert not await ws.profile()
    assert len(kit.loop._planner.calls) == 4
    assert "Task handled." in kit.loop._planner.calls[-1][1][0].text
    assert "/setup" not in kit.loop._planner.calls[-1][1][0].text


async def test_unsafe_unrelated_and_invalid_replies_never_become_defaults(db):
    ws, kit, send = await chat(db, plan(), result("answer", name="invented"), Turn(text="nonsense"))
    await send(1, "Hello", forwarded=True)
    assert await ws.needs_bootstrap()
    await send(2, "/setup")
    await send(3, "I'm Jo")
    await send(4, "/setup")
    await send(5, "no thanks")
    await send(6, "/setup")
    await send(7, "password: secretsecret")
    assert "secretsecret" not in repr(kit.loop._planner.calls)
    assert not await ws.profile()
    assert not (await kit.loop.memory_access.read())[0]


async def test_controls_and_concurrent_profile_edits_fence_the_setup(db):
    ws, kit, send = await chat(db)
    await send(1, "/setup")
    stale = await ws.setup_marker()
    await ws.advance_setup(stale, "moved")
    with pytest.raises(AccessChanged):
        await ws.advance_setup(stale, "", additions=("Name: Nia",))

    async def change(*args, **kwargs):
        async with kit.loop.memory_access.change(LEGACY.model_copy(update={"private": True})):
            pass
        return result("answer", name="Nia")

    kit.loop._planner.complete = AsyncMock(side_effect=change)
    assert not await send(2, "Nia")
    assert not await ws.profile()
    assert await ws.setup_marker() == "moved"
    await send(3, "/setup")
    assert kit.loop._planner.complete.await_count == 1


async def test_missed_question_and_old_quotes_cannot_capture_answers(db, monkeypatch):
    ws, kit, send = await chat(db, plan(), result("answer", name="Liv"), plan())
    with monkeypatch.context() as patch:
        patch.setattr(kit.connector, "send_to_user", AsyncMock(return_value=""))
        assert not await send(1, "/setup")
    assert (await kit.loop._inbound_states.recent())[0].status == "failed"
    assert await send(2, "How is the weather?") == ["Task handled."]
    await send(3, "/setup")
    await send(4, "I'm Liv", reply_to_id="m2")
    assert [e.text for e in await ws.profile()] == ["Name: Liv"]
    assert await send(5, "Use that", reply_to_id="m2") == ["Task handled."]
    assert len(await ws.profile()) == 1


async def test_exact_profile_for_new_and_completed_setup(db):
    ws, _, send = await chat(
        db,
        result(
            "answer",
            name="Sam",
            occupation="engineering student",
            organization="North College",
            tone="concise",
            language="French",
            focus="project planning",
            projects="Orion",
            location="Paris",
            timezone="Europe/Paris",
            interests="cycling",
            instructions="Use metric units",
        ),
        result("answer", full_name="Sam Rivera", name="Rivera"),
    )
    assert "full name" in (await send(1, "/setup"))[0]
    await send(
        2,
        "Call me Sam, engineering student at North College in Paris (Europe/Paris). French, concise, project planning, Orion, cycling. Use metric units.",
    )
    assert not await ws.setup_marker()
    assert "full name" in (await send(3, "/setup"))[0]
    await send(4, "My full name is Sam Rivera")
    assert {e.text for e in await ws.profile()} == {
        "Name: Sam",
        "Full name: Sam Rivera",
        "Occupation: engineering student",
        "Organization: North College",
        "Location: Paris",
        "Time zone: Europe/Paris",
        "Focus: project planning",
        "Language: French",
        "Tone: concise",
        "Projects: Orion",
        "Interests: cycling",
        "Custom instructions: Use metric units",
    }
    assert not await ws.setup_marker()


async def test_mixed_answer_repairs_only_the_inexact_spans(db):
    ws, kit, send = await chat(
        db,
        result(
            "answer",
            name="May",
            full_name="May Lake",
            occupation="student",
            focus="physics",
            tone="brief",
        ),
        Turn(text='{"occupation":"study physics","name":"invented"}'),
    )
    await send(1, "/setup")
    await send(2, "I am May Lake, call me May. I study physics. Be brief.")
    assert {e.text for e in await ws.profile()} == {
        "Full name: May Lake",
        "Name: May",
        "Occupation: study physics",
        "Focus: physics",
        "Tone: brief",
    }
    assert len(kit.loop._planner.calls) == 2


async def test_record_lookup_excludes_suggestions_and_conflicting_names(db):
    from aether.agent.introduction import record_name

    ws, _, _ = await chat(db)
    await ws.remember("Name: Mimi", "profile", source="user")
    await ws.remember("Full name: Someone Else", "profile")
    assert not await record_name(ws)
    await ws.remember("Full name: Mira Stone", "profile", source="user")
    assert await record_name(ws) == "Mira Stone"
    await ws.remember("Legal name: Mia Stone", "profile", source="user")
    assert not await record_name(ws)
