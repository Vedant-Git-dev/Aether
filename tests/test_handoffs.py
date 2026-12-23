"""A work reference is neither a login nor access to the home conversation."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from fakes import FakeProvider, FakeSurfaceConnector
from test_agent_loop import _msg
from test_api_routes import _app, _client
from test_memory_access import AUTH, _chat
from test_memory_control import _world
from test_work import change, start

from aether.llm.types import Turn
from aether.memory.access import LEGACY, at_revision
from aether.memory.work import WorkStore
from aether.scope import AccessChanged

pytestmark = pytest.mark.integration


@pytest.fixture
async def linked(db):
    world = await _world(db)
    access = world.control.access
    async with access.change(LEGACY.model_copy(update={"continuity": "handoff"})):
        pass
    kit = _chat(world, db, FakeProvider([Turn(text="Proposed wording")]))
    loop = kit.loop
    loop._config.continuity_ceiling = "handoff"
    kit.connector.approval_destination = [1, "1"]
    kit.home = FakeSurfaceConnector("discord")
    kit.home.approval_destination = [1, 1]
    kit.home.handoff_session = kit.connector.handoff_session = "started"
    loop._config.messaging.discord.owner_id = 1
    loop._surfaces.add_connectors([kit.home])
    kit.store = loop._work = WorkStore(
        access, enabled=True, endpoints=lambda: loop._surfaces.handoff_endpoints()
    )
    kit.key = uuid4()
    kit.scope = loop._surfaces.endpoint(kit.home)
    with at_revision(1):
        await kit.store.change(
            kit.key,
            start("secret title").model_copy(update={"objective": "Review the plan"}),
            home=kit.scope.key,
        )
        await kit.store.change(uuid4(), start("other work"), home=kit.scope.key)
        await kit.store.change(
            kit.key, change("add_output", 1, title="hidden name", draft="old words")
        )
        await kit.store.change(
            kit.key, change("revise_output", 2, output=2, version=1, draft="selected text")
        )
    kit.app = _app(memory_control=world.control)
    kit.app.state.work = kit.store
    return kit


TARGET = {"endpoint": "telegram", "output": 2, "version": 2}


async def share(kit, **target):
    preview = await kit.store.change(kit.key, change("preview_handoff", 3, **target))
    await kit.store.change(kit.key, change("handoff", 3, review=preview["review"], **target))
    return (await kit.store.inspect(key=kit.key))["items"][0]["handoff"]["command"]


async def ask(kit, text, **options):
    message = replace(_msg(text), message_id=uuid4().hex, **options)
    await kit.loop.handle_inbound(message)
    await kit.loop._tick()
    return message


async def test_verified_handoff_is_transient_and_returns_to_original_work(linked, db):
    kit = linked
    command = await share(kit, **TARGET)
    assert kit.key.hex not in command
    message = await ask(kit, command)
    assert kit.connector.sent == ["Objective: Review the plan\n\nSelected draft:\nselected text"]
    await kit.loop.handle_inbound(message)
    await kit.loop._tick()
    await ask(kit, command + " Suggest a revision")
    assert (
        kit.connector.sent[-1] == "Suggestion only, not saved:\nProposed wording"
        and len(kit.connector.sent) == 2
    )
    assert not kit.home.sent
    calls = kit.loop._providers.for_role("reasoning").calls
    assert len(calls) == 1 and not calls[0][2]
    assert "selected text" in str(calls) and "Suggest a revision" in str(calls)
    for hidden in ("secret title", "old words", "hidden name", "other work", command):
        assert hidden not in str(calls)
    assert not kit.events.ingest_calls and not kit.traces.created
    assert not await db.fetchval("SELECT count(*) FROM chat_messages")
    assert not await db.fetchval("SELECT count(*) FROM deliveries")
    with at_revision(1):
        destination = kit.loop._surfaces.endpoint(kit.connector)
        assert not (await kit.store.inspect(home=destination.key))["items"]
    await kit.store.change(kit.key, change("revoke_handoff", 4))
    await ask(kit, command)
    assert kit.connector.sent[-1] == "This reference is unavailable. Check Tasks."
    await kit.store.change(kit.key, change("select", 5))
    with at_revision(1):
        assert (await kit.store.inspect(home=kit.scope.key, key=kit.key))["items"][0]["selected"]


async def test_preview_requires_panel_and_binds_exact_subset_and_destination(linked, db):
    kit = linked
    url = f"/api/work/{kit.key}"
    async with _client(kit.app) as client:

        async def post(action, **target):
            return await client.post(url, json=change(action, 3, **target).model_dump())

        assert (await post("preview_handoff", **TARGET)).status_code == 401
        client.headers.update(AUTH)
        page = (await client.get(url)).json()["items"][0]
        assert page["destinations"] == [
            {"endpoint": "telegram", "plain": "Telegram private chat for account 1"}
        ]
        assert (await post("preview_handoff", endpoint="discord")).status_code == 409
        assert (await post("preview_handoff", **dict(TARGET, version=1))).status_code == 409
        preview = await post("preview_handoff", **TARGET)
        assert preview.headers["cache-control"] == "no-store"
        assert "selected text" in preview.text and "secret title" not in preview.text
        review = preview.json()["review"]
        assert (await post("handoff", endpoint="telegram", review=review)).status_code == 409
        with at_revision(1), pytest.raises(AccessChanged):
            await kit.store.change(
                kit.key, change("handoff", 3, review=review, **TARGET), home=kit.scope.key
            )
        kit.connector.account_binding = ("new", "2")
        assert (await post("handoff", review=review, **TARGET)).status_code == 409
        review = (await post("preview_handoff", **TARGET)).json()["review"]
        results = await asyncio.gather(
            *(post("handoff", review=review, **TARGET) for _ in range(2))
        )
        assert sorted(r.status_code for r in results) == [200, 409]
        link = (await client.get(url)).json()["items"][0]["handoff"]
        sealed = await db.fetchval("SELECT body_enc FROM work_items WHERE id=$1", kit.key)
        assert link["command"][-32:].encode() not in sealed and b"telegram" not in sealed
        assert not kit.connector.sent and not kit.home.sent


@pytest.mark.parametrize(
    "reason",
    [
        "owner",
        "account",
        "reconnect",
        "restarted_connector",
        "home",
        "restart",
        "private",
        "expired",
        "edit",
        "forgotten",
        "disabled",
        "tamper",
        "forwarded",
        "quoted",
    ],
)
async def test_denials_reveal_neither_presence_nor_content(linked, reason, monkeypatch):
    from aether.memory import handoffs

    kit = linked
    code = await share(kit, **TARGET)
    surfaces = kit.loop._surfaces
    options = {}
    if reason == "owner":
        kit.loop._config.messaging.telegram.owner_id = 2
        kit.connector.approval_destination = [2, "2"]
        options.update(actor_id=2, chat_ref="2")
    elif reason == "account":
        kit.connector.account_binding = ("another", "1")
    elif reason == "reconnect":
        surfaces.add_connectors([surfaces.remove_connector("telegram")])
    elif reason == "restarted_connector":
        kit.connector.handoff_session = "another session"
    elif reason == "home":
        kit.home.approval_destination = [1, 2]
    elif reason == "restart":
        from aether.agent.loop import SurfaceFanout

        kit.loop._surfaces = SurfaceFanout(surfaces.connectors)
    elif reason == "private":
        async with kit.store.access.change(LEGACY.model_copy(update={"private": True})):
            pass
    elif reason == "expired":
        from time import time
        from types import SimpleNamespace

        now = time()
        monkeypatch.setattr(handoffs, "time", SimpleNamespace(time=lambda: now + 900))
    elif reason == "edit":
        await kit.store.change(
            kit.key, change("revise_output", 4, output=2, version=2, draft="private replacement")
        )
    elif reason == "forgotten":
        await kit.store.change(kit.key, change("forget", 4))
    elif reason == "disabled":
        kit.store.endpoints = None
    elif reason == "tamper":
        code = code[:-1] + ("1" if code.endswith("0") else "0")
    elif reason == "forwarded":
        options["forwarded"] = True
    elif reason == "quoted":
        options["reply_to_id"] = "1"
    await ask(kit, code + " continue", **options)
    await ask(kit, "/handoff " + "0" * 64, **options)
    assert kit.connector.sent == ["This reference is unavailable. Check Tasks."] * 2
    assert not kit.home.sent and not kit.loop._providers.for_role("reasoning").calls
    assert not kit.events.ingest_calls and not kit.traces.created


async def test_revocation_during_model_switch_discards_answer(linked, db):
    kit = linked
    code = await share(kit, endpoint="telegram")
    await ask(kit, code + " help")
    first = kit.loop._providers.for_role("reasoning")
    assert "Review the plan" in str(first.calls) and "selected text" not in str(first.calls)
    provider = FakeProvider([], model="another-model")
    kit.loop._providers._provider = provider
    started, release = asyncio.Event(), asyncio.Event()

    async def revoke(system, messages, tools):
        assert not tools and "Review the plan" in str(messages)
        started.set()
        await release.wait()
        return Turn(text="restricted reply")

    provider.complete = revoke
    turn = asyncio.create_task(ask(kit, code + " continue"))
    await asyncio.wait_for(started.wait(), 5)
    await kit.store.change(kit.key, change("revoke_handoff", 4))
    release.set()
    await turn
    assert len(kit.connector.sent) == 1 and not kit.home.sent
    assert not await db.fetchval("SELECT count(*) FROM deliveries")
    assert not kit.loop._resumes and not kit.traces.created
    assert (await kit.store.inspect(key=kit.key))["items"][0]["revision"] == 5


async def test_restricted_sources_and_size_boundary(linked, db):
    from test_media_store import PNG

    from aether.config import MediaConfig
    from aether.media.store import MediaStore
    from aether.memory.storage import OutputUnavailable

    store = linked.store
    media = MediaStore(db, store.cipher, MediaConfig())
    file = await media.put(PNG, origin="generated")
    for secret in ("https://files.example/item?signature=marker", "password: confidential"):
        key = uuid4()
        await store.change(key, start("Panel").model_copy(update={"objective": secret}))
        with pytest.raises(OutputUnavailable):
            await store.change(key, change("preview_handoff", 1, endpoint="discord"))
    key = uuid4()
    await store.change(key, start("Panel"))
    await store.change(
        key,
        change(
            "add_output", 1, title="Hidden attachment", kind="artifact", reference=file.media_id
        ),
    )
    with pytest.raises(AccessChanged):
        await store.change(
            key, change("preview_handoff", 2, endpoint="discord", output=2, version=1)
        )
    draft = "é" * 900
    await store.change(key, change("add_output", 2, title="Long draft", draft=draft))
    with pytest.raises(OutputUnavailable):
        await store.change(
            key, change("preview_handoff", 3, endpoint="discord", output=3, version=1)
        )
    before = await store.change(key, change("preview_handoff", 3, endpoint="discord"))
    with pytest.raises(AccessChanged):
        await store.change(key, change("handoff", 3, endpoint="telegram", review=before["review"]))
    await store.change(key, change("handoff", 3, endpoint="discord", review=before["review"]))
    code = (await store.inspect(key=key))["items"][0]["handoff"]["command"]
    await ask(linked, code, surface="discord")
    assert linked.home.sent == ["Objective: Review Panel"] and not linked.connector.sent
    async with store.access.change(LEGACY.model_copy(update={"private": True})):
        pass
    from aether.memory.work import WorkChange

    await WorkStore(store.access).change(
        key, WorkChange(action="revoke_handoff", revision=4, access_revision=2)
    )
    assert "handoff" not in (await store.inspect(key=key))["items"][0]


async def test_unsolicited_effect_and_failed_delivery_are_never_replayed(linked, db, caplog):
    from unittest.mock import AsyncMock

    from aether.llm.types import ToolCall

    kit = linked
    command = await share(kit, **TARGET)
    provider = kit.loop._providers.for_role("reasoning")
    provider.turns = [
        Turn(tool_calls=[ToolCall("test", "work__change", {})], text="Sent the proposal")
    ]
    await ask(kit, command + " send it")
    assert kit.connector.sent == ["I couldn't prepare a short text reply. Nothing was saved."]
    assert not kit.executed and not kit.approvals.created
    kit.connector.send_to_user = AsyncMock(side_effect=TimeoutError("selected text"))
    message = await ask(kit, command)
    await kit.loop.handle_inbound(message)
    await kit.loop._tick()
    kit.connector.send_to_user.assert_awaited_once()
    assert not await db.fetchval("SELECT count(*) FROM deliveries")
    assert not kit.home.sent and "selected text" not in caplog.text
    assert not kit.traces.created and not kit.loop._resumes


async def test_reviewed_read_continues_across_model_changes_without_a_new_profile(linked):
    kit = linked
    command = await share(kit, **TARGET)
    for number in range(10):
        model = FakeProvider([Turn(text="A suggestion")], model=f"model-{number % 2}")
        kit.loop._providers._provider = model
        await ask(kit, command + f" Review paragraph {number}")
        assert len(model.calls) == 1
        _, messages, tools = model.calls[0]
        assert not tools and [msg.text for msg in messages] == [
            "Objective: Review the plan\n\nSelected draft:\nselected text",
            f"Review paragraph {number}",
        ]
    assert len(kit.connector.sent) == 10 and not kit.home.sent
    assert not kit.events.ingest_calls and not kit.executed
    assert (await kit.store.inspect(key=kit.key))["items"][0]["revision"] == 4
