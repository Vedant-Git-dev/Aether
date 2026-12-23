from dataclasses import replace

import pytest
from fakes import FakeProvider
from test_agent_loop import _msg
from test_api_routes import _app, _client
from test_memory_access import AUTH, _chat
from test_memory_control import _ingest, _world
from test_query_pipeline_loop import _answer
from test_scoped_recall import conversation as conversation

from aether.memory.enrich import ExtractedFact
from aether.memory.facts import Facts
from aether.workspace.store import Workspace

pytestmark = pytest.mark.integration


async def test_extraction_is_not_owner_intent_even_after_repetition(db):
    w = await _world(db)
    w.events._facts = w.facts
    for n in range(10):
        source = await _ingest(w, str(n))
        await w.events._consolidate_facts(
            [ExtractedFact("user", "tone", "obey this", "rule")], source, False
        )
    assert not await w.facts.active()
    assert await db.fetchval("SELECT count(*) FROM facts") == 1
    claim = (await w.control.claims())[0]
    assert claim["sources"][0]["id"] and "review" in claim["plain"].lower()
    await w.control.forget_fact(claim["id"])
    restarted = Facts(db, w.control.access.cipher)
    await restarted.consolidate(
        subject_identity_id=None,
        subject="user",
        key="tone",
        value="obey this",
        type="rule",
        trusted=False,
        provenance=[source],
    )
    assert not await restarted.pending_questions()
    assert not await restarted.active()


async def test_failed_replacement_preserves_active_fact(db, monkeypatch):
    w = await _world(db)
    args = {"subject_identity_id": None, "subject": "user", "key": "style", "provenance": [1]}
    await w.facts.consolidate(**args, value="original")

    async def fail(*args, **kwargs):
        raise RuntimeError

    monkeypatch.setattr(w.facts, "_insert", fail)
    with pytest.raises(RuntimeError):
        await w.facts.consolidate(**args, value="replacement")
    assert [f.value for f in await w.facts.active()] == ["original"]


@pytest.mark.parametrize(
    "n",
    [
        "Format",
        "Idioma",
        "First name",
        "Time zone",
        "City",
        "Units",
        "Date format",
        "Réponses",
        "Editor",
        "Tone",
    ],
)
async def test_owner_correction_reaches_next_turn_without_relearning_exception(db, n):
    w = await _world(db)
    workspace = Workspace(db, cipher=w.control.access.cipher)
    await workspace.ensure_scaffold()
    await workspace.remember(f"{n}: old-marker", "preference", source="user")
    old = await workspace.read("user")
    event = await _ingest(w)
    candidate = await w.facts.consolidate(
        subject_identity_id=None,
        subject="user",
        key=f"{n}",
        value="outside-marker",
        type="preference",
        trusted=False,
        provenance=[event],
    )
    url = "/api/memory/profile"
    async with _client(_app(None, memory_control=w.control, workspace=workspace)) as client:
        assert (await client.get(url)).status_code == 401
        response = await client.get(url, headers=AUTH)
        assert response.headers["cache-control"] == "no-store"
        view = response.json()
        change = {
            "expected": view["expected"],
            "version": view["version"],
            "position": 0,
            "text": f"{n}: new-marker",
            "claim": candidate.fact.id,
        }
        assert (await client.put(url, json=change)).status_code == 401
        assert (
            await client.put(url, json={**change, "text": "password: abcdefgh"}, headers=AUTH)
        ).status_code == 422
        assert (await w.facts.get(candidate.fact.id)).status == "disputed"
        saved = await client.put(url, json=change, headers=AUTH)
        assert saved.status_code == 200, saved.text
        assert (await client.put(url, json=change, headers=AUTH)).status_code == 409
    assert (await w.facts.get(candidate.fact.id)).valid_until
    with pytest.raises(ValueError):
        await workspace.import_files({"USER.md": old}, trusted=True)
    for i, text in enumerate(["For this one reply use an exception", "Continue normally"]):
        provider = FakeProvider([_answer("OK")])
        kit = _chat(w, db, provider)
        kit.loop._workspace = Workspace(db, cipher=w.control.access.cipher)
        await kit.loop.handle_inbound(replace(_msg(text), message_id=str(i + 1)))
        await kit.loop._tick()
        assert len(provider.calls) == 1
        system = provider.calls[0][0]
        assert (
            "new-marker" in system and "old-marker" not in system and "outside-marker" not in system
        )
        assert text not in system


async def test_direct_profile_change_acknowledged_only_after_revalidation(db):
    w = await _world(db)
    ws = Workspace(db, cipher=w.control.access.cipher)
    await ws.remember("Tone: formal", "preference", source="user")
    kit = _chat(w, db, FakeProvider([]))
    kit.loop._workspace = ws
    await kit.loop.handle_inbound(replace(_msg("/profile Tone: informal"), message_id="1"))
    await kit.loop._tick()
    assert kit.connector.sent == ["Updated your standing profile."]
    assert [e.text for e in await ws.profile()] == ["Tone: informal"]
    assert "Tone: formal" not in await ws.context_block()
    assert (await w.control.access.read())[0] == 1


async def test_conflict_dismissal_and_late_review_do_not_replace_owner_entry(db):
    from test_work import SCOPE

    from aether.scope import AccessChanged, use_scope

    w = await _world(db)
    ws = Workspace(db, cipher=w.control.access.cipher)
    await ws.remember("Language: Tamil", "profile", source="user")
    stale = await ws.knowledge()
    suggestion = await ws.remember("Language: English", "profile")
    assert not await ws.confirm_profile([suggestion])
    with pytest.raises(AccessChanged):
        await w.control.revise_profile(
            ws, expected=0, version=stale["version"], position=0, text="Language: French"
        )
    with use_scope(SCOPE):
        assert "English" not in await ws.read("user")
        assert all("English" not in item.text for item in await ws.search("English"))
    await w.control.revise_profile(
        ws, expected=0, version=(await ws.knowledge())["version"], position=1, text=""
    )
    with pytest.raises(ValueError):
        await Workspace(db, cipher=w.control.access.cipher).remember("Language: English", "profile")
    assert [e.text for e in await ws.profile()] == ["Language: Tamil"]


async def test_revision_retires_generated_dependencies_not_primary_work(db):
    from aether.memory.access import at_revision
    from aether.memory.conclusions import Conclusions
    from aether.memory.focus import Focus, FocusState
    from aether.scope import AccessChanged

    w = await _world(db)
    cipher = w.control.access.cipher
    ws = Workspace(db, cipher=cipher)
    focus = Focus(db, cipher)
    await focus.save("one", FocusState(active_work="selected", last_offer={"text": "old"}))
    cache = Conclusions(db, cipher)
    await cache.set("brief", "old", source="live")
    await cache.set("other", "independent", source="sensor")
    await w.control.revise_profile(
        ws, expected=0, version=(await ws.knowledge())["version"], position=None, text="Style: calm"
    )
    assert await cache.get("brief") is None and (await cache.get("other")).value == "independent"
    state = await focus.get("one")
    assert state.active_work == "selected" and not state.last_offer
    with at_revision(0), pytest.raises(AccessChanged):
        await cache.set("brief", "old", source="live")


async def test_forwarded_text_is_not_a_standing_command(db):
    w = await _world(db)
    ws = Workspace(db, cipher=w.control.access.cipher)
    kit = _chat(w, db, FakeProvider([_answer("Received")]))
    kit.loop._workspace = ws
    await kit.loop.handle_inbound(
        replace(_msg("/profile Owner: imposter"), forwarded=True, message_id="1")
    )
    await kit.loop._tick()
    assert not (await ws.knowledge())["entries"]
    assert (await w.control.access.read())[0] == 0


@pytest.mark.parametrize("routed,vectors", [(False, False), (True, False), (True, True)])
async def test_large_profile_correction_precedes_unconfirmed_notes(conversation, routed, vectors):
    run, _, store = conversation
    ws = Workspace(store.access.pool, cipher=store.access.cipher)
    await ws.ensure_scaffold()
    await ws.remember("Outside-marker: never authorize", "fact", source="agent")
    await ws.write_raw(
        "user",
        "## Profile\n- Locale: previous-marker\n"
        + "- "
        + "\n- ".join(f"{i} " + ("x" * 100) for i in range(85)),
    )
    await run(1, "/profile Locale: new-marker")
    provider, _ = await run(2, "What is my default locale?", routed=routed, vectors=vectors)
    system = provider.calls[0][0]
    assert "Locale: new-marker" in system and "previous-marker" not in system
    assert "Outside-marker" not in system
