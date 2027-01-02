"""Recover authorized originals outside the hot file, vector and dialogue windows."""

import pytest
from fakes import FakeEmbedder
from test_media_library import storage
from test_native_tools import NativeKit
from test_whatsapp_owner import chat as chat
from test_whatsapp_sync import link as link

from aether.authz.audit import AuditLog
from aether.config import ContactsConfig
from aether.memory.access import at_revision
from aether.memory.events import EventStore
from aether.memory.vectors import VectorMemory
from aether.origin import owner_message, use_origin
from aether.scope import RecallScope, use_scope

pytestmark = pytest.mark.integration


async def test_old_passage_and_label_variants_survive_restart(db):
    store, _, _ = storage(db)
    events = EventStore(db, store._cipher, AuditLog(db), ContactsConfig())
    embedder = FakeEmbedder()
    writer = VectorMemory(db, store._cipher, embedder)
    scope = RecallScope("telegram", "me", "account", "me", "live")
    with use_scope(scope), use_origin(owner_message()), at_revision(0):
        for n in range(20):
            name = f"sample-{n}.txt"
            data = "PAY ROLL | client Blue" if not n else f"unrelated notes {n}"
            mid = (await store.put(data.encode(), filename=name, origin="telegram")).media_id
            item = await events.ingest(
                source="telegram",
                kind="shared_doc",
                owner_chat=True,
                payload={"media_id": mid, "filename": name, "text": data},
                meta={"memory_revision": 0, "source_message": str(n)},
                dedup_key=f"upload-{n}",
            )
            if n < 2:
                await writer.index_doc(
                    item.event_id,
                    "telegram",
                    name,
                    [("page 3", ("zircon " if not n else "jasper ") * 35)],
                )
            if not n:
                original = item.event_id
        cold = VectorMemory(db, store._cipher, embedder)
        await cold.load_cache(max_chunks=1)
        assert not await cold.search("zircon", min_similarity=0.7)
        kit = NativeKit(events=events, media=store, vectors=cold)
        hit = await kit.run("find_media", {"match": "unseen", "alternatives": ["zircon"]})
        assert "sample-0.txt" in hit and "zircon" in hit
        offline = NativeKit(events=events, media=store)
        args = {"match": "payroll", "alternatives": ["pay roll", "client blue"]}
        result = await offline.run("find_media", args)
        assert result.count("sample-0.txt") == 1 and "client Blue" in result
        assert "sample-0.txt" not in await offline.run("find_media", {**args, "kind": "video"})
        with at_revision(1):
            assert "zircon" not in await kit.run("find_media", {"match": "zircon"})
        await db.execute("DELETE FROM events WHERE id=$1", original)
        assert "sample-0.txt" not in await offline.run("find_media", args)


async def test_recover_links_across_pages_and_enforce_permissions(db):
    from aether.agent.traces import Traces
    from aether.chat import ChatHistory
    from aether.memory.file_links import file_history, related_files

    store, _, _ = storage(db)
    cipher = store._cipher
    events = EventStore(db, cipher, AuditLog(db), ContactsConfig())
    scope = RecallScope("telegram", "me", "account", "me", "live")
    traces = Traces(db, cipher)
    history = ChatHistory(db, cipher)
    with use_scope(scope), use_origin(owner_message()), at_revision(0):
        mid = (await store.put(b"draft", filename="scan.txt", origin="telegram")).media_id
        await events.ingest(
            source="telegram",
            kind="shared_doc",
            owner_chat=True,
            payload={"media_id": mid, "text": "draft"},
            meta={"source_message": "doc", "memory_revision": 0},
        )
        async with db.acquire() as conn, conn.transaction():
            for i in range(131):
                question = ("Orchid shipping", "Saffron contract")[i] if i < 2 else "unrelated"
                await history._insert(conn, "telegram", "in", question, scope.key, str(i), None, {})
                await history._insert(
                    conn,
                    "telegram",
                    "out",
                    "response",
                    scope.key,
                    str(i),
                    None,
                    {"files": ["doc"]} if i == 0 else {},
                )
        for i in range(67):
            await traces.create(
                kind="turn",
                label="request",
                payload={
                    "scope": scope.key,
                    "file_history": scope.key,
                    "memory_revision": 0,
                    "trigger": {"messages": [{"text": "Aster testing" if not i else "unrelated"}]},
                    "calls": [
                        {
                            "name": "example__publish",
                            "status": "ok",
                            "decision": "allow",
                            "file_context": {"available": [], "inspected": ["doc"]},
                        }
                    ],
                },
            )
        kit = NativeKit(events=events, media=store, traces=traces)
        assert "Aster" in await kit.run("explain_decision", {"about": "Aster"})
        assert not await related_files("Orchid", history, traces, None)
        with file_history(history=True, decisions=True):
            assert "doc" in await related_files("Orchid", history, traces, None)
            assert "Saffron" in await history.discussions.search(
                "Saffron", exclude=set(), limit=1, episodes=True
            )
            args = {"match": "unknown", "related_work": "Aster"}
            result = await kit.run("find_media", args)
            assert "scan.txt" in result and "inspected before" in result
            with at_revision(1):
                assert "scan.txt" not in await kit.run("find_media", args)
            with use_scope(RecallScope("telegram", "other", "other", "other", "other")):
                assert not await related_files("Orchid", history, traces, None)
                assert "scan.txt" not in await kit.run("find_media", args)
            await db.execute("DELETE FROM events")
            assert "scan.txt" not in await kit.run("find_media", args)


@pytest.mark.parametrize("value", ["ledger copy", "ledger-copy", "ledger_copy"])
async def test_split_headings_are_adjacent_and_not_a_dictionary(db, value):
    from aether.media.library import index_next

    store, access, budget = storage(db)
    events = EventStore(db, store._cipher, AuditLog(db), ContactsConfig())
    with (
        use_scope(RecallScope("telegram", "me", "account", "me", "live")),
        use_origin(owner_message()),
        at_revision(0),
    ):
        for i, body in enumerate((value, "ledger other copy")):
            name = f"original-{i}.txt"
            mid = (await store.put(body.encode(), filename=name, origin="telegram")).media_id
            await events.ingest(
                source="telegram",
                kind="shared_doc",
                owner_chat=True,
                payload={"media_id": mid, "text": "preview"},
                meta={"memory_revision": 0, "source_message": str(i)},
                dedup_key=f"item-{i}",
            )
            assert await index_next(store, access, budget)
        kit = NativeKit(events=events, media=store)
        result = await kit.run("find_media", {"match": "ledgercopy"})
        assert "original-0.txt" in result and "original-1.txt" not in result


async def test_pending_link_does_not_imply_success(db):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from aether.agent.traces import Traces
    from aether.memory.file_links import file_history, related_files

    store, _, _ = storage(db)
    traces = Traces(db, store._cipher)
    scope = RecallScope("telegram", "me", "account", "me", "live")
    approvals = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status="approved")))
    with (
        use_scope(scope),
        use_origin(owner_message()),
        at_revision(0),
        file_history(history=True, decisions=True),
    ):
        await traces.create(
            kind="turn",
            payload={
                "file_history": scope.key,
                "memory_revision": 0,
                "trigger": {"messages": [{"text": "Dahlia release"}]},
                "calls": [
                    {
                        "name": "example__publish",
                        "status": "pending",
                        "approval_id": 1,
                        "file_context": {
                            "available": ["one"],
                            "inspected": ["two"],
                            "inputs": ["three"],
                        },
                    }
                ],
            },
        )
        assert not await related_files("Dahlia", None, traces, approvals)
        approvals.get.return_value.status = "executed"
        links = await related_files("Dahlia", None, traces, approvals)
        assert (
            "Available" in links["one"]
            and "inspected" in links["two"]
            and "Verified" in links["three"]
        )
        with file_history(history=True, decisions=False):
            assert not await related_files("Dahlia", None, traces, approvals)


@pytest.mark.parametrize(
    "case", ["unique", "ambiguous", "retry", "false_receipt", "wrong_id", "unsupported_caption"]
)
async def test_delivery_uses_search_evidence_and_records_actual_inputs(chat, db, case):
    ambiguous = case == "ambiguous"
    from fakes import FakeProvider, FakeRegistry
    from test_whatsapp_owner import incoming, with_history
    from test_whatsapp_sync import file

    from aether.agent.traces import Traces
    from aether.connectors.attachments import AttachmentProcessor
    from aether.llm.types import ToolCall, Turn

    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db)
    loop._events, loop._media = wa.sync.events, wa.sync.media
    loop._traces = Traces(db, wa.store.cipher)
    loop._attachments = AttachmentProcessor(
        FakeRegistry(FakeProvider([])), loop._events, media=loop._media
    )
    loop._tools = NativeKit(
        events=loop._events, media=loop._media, surfaces=loop._surfaces, traces=loop._traces
    ).registry
    for i in range(1 + int(ambiguous)):
        bridge.data = f"Elm inventory revision {i}".encode()
        await wa.sync.receive(
            wa.access,
            incoming(
                wa,
                f"upload-{i}",
                "save",
                flags=["caption"],
                attachments=[file(bridge.data, filename=f"record-{i}.txt")],
            ),
        )
        await loop._tick()
    mid = await db.fetchval("SELECT min(id) FROM media_blobs")
    await wa.stop()
    await wa.resume_link()
    loop._planner = FakeProvider(
        [
            Turn(
                text='{"choice":"new","local":false,"file_queries":["Elm inventory"],"return_file":"Send the Elm inventory"}'
            )
        ]
    )
    loop._providers = FakeRegistry(
        FakeProvider(
            [
                Turn(
                    tool_calls=[
                        ToolCall(
                            "return",
                            "media__share",
                            {
                                "media_id": mid,
                                "text": "Your inventory.",
                                "_plain": "Returning the requested document.",
                            },
                        )
                    ]
                ),
                Turn(text="Which revision?" if ambiguous else "Here it is."),
            ]
        )
    )
    if case == "retry":
        loop._planner = FakeProvider(
            [
                Turn(
                    text='{"choice":"new","local":false,"file_queries":["stock register"],"return_file":"Send the Elm inventory"}'
                )
            ]
        )
    loop._planner.turns.append(
        Turn(
            text='{"destination":"file","context":"ordinary","lookup":true,"change":"Send the Elm inventory"}'
        )
    )
    if case == "unsupported_caption":
        loop._planner.turns[0] = Turn(
            text='{"choice":"new","local":false,"file_queries":["Elm inventory"],"related_work":"Elm","return_file":"Send the Elm inventory"}'
        )
        loop._providers._provider.turns[0].tool_calls[0].arguments["text"] = (
            "This is the document I used."
        )
        loop._providers._provider.turns.insert(1, Turn(text='{"claims_origin":true}'))
    if case == "wrong_id":
        other = await loop._media.put(b"other bytes", filename="other.txt", origin="workspace")
        loop._providers._provider.turns[0].tool_calls[0].arguments["media_id"] = other.media_id
    if case == "false_receipt":
        loop._providers = FakeRegistry(FakeProvider([Turn(text="I sent your file.")]))
    await wa.sync.receive(wa.access, incoming(wa, "request", "Send the Elm inventory"))
    await loop._tick()
    trace = (await loop._traces.recent(1))[0].payload
    assert trace["calls"][0]["name"] == "media__find"
    if case == "false_receipt":
        assert not bridge.data_file and "I sent" not in bridge.sent[-1].text
        assert "didn’t send" in bridge.sent[-1].text
        return
    if case == "retry":
        assert [c["status"] for c in trace["calls"][:2]] == ["empty", "ok"]
    if ambiguous or case == "wrong_id":
        assert not bridge.data_file
        assert "file_history" not in trace
    else:
        assert bridge.data_file == bridge.data
        assert trace["file_history"] == loop._surfaces.endpoint(wa).history_key(0)
        delivery = next(c for c in trace["calls"] if c["name"] == "media__share")
        assert delivery["file_context"]["inputs"] == ["upload-0"]
        if case == "unsupported_caption":
            assert "couldn’t verify" in bridge.sent[-1].text
            assert "document I used" not in bridge.sent[-1].text


async def test_unverified_source_claim_cannot_survive_recheck(chat, db):
    from fakes import FakeProvider, FakeRegistry
    from test_whatsapp_owner import incoming, with_history
    from test_whatsapp_sync import file

    from aether.connectors.attachments import AttachmentProcessor
    from aether.llm.types import Turn

    wa, bridge, kit, _ = chat
    loop = with_history(wa, kit, db)
    loop._events, loop._media = wa.sync.events, wa.sync.media
    loop._attachments = AttachmentProcessor(
        FakeRegistry(FakeProvider([])), loop._events, media=loop._media
    )
    loop._tools = NativeKit(
        events=loop._events, media=loop._media, surfaces=loop._surfaces
    ).registry
    bridge.data = b"Travel budget, Dalston"
    await wa.sync.receive(
        wa.access,
        incoming(
            wa,
            "upload",
            "save",
            flags=["caption"],
            attachments=[file(bridge.data, filename="costs.txt")],
        ),
    )
    await loop._tick()
    loop._planner = FakeProvider(
        [
            Turn(
                text='{"choice":"current","local":false,"file_queries":["Dalston"],"related_work":"travel budget"}'
            )
        ]
    )
    answers = FakeProvider(
        [Turn(text="I based your trip on default prices."), Turn(text='{"claims_origin":true}')]
    )
    loop._providers = FakeRegistry(answers)
    await wa.sync.receive(
        wa.access, incoming(wa, "challenge", "Which source did you use for Dalston?")
    )
    await loop._tick()
    assert "costs.txt" in bridge.sent[-1].text
    assert "couldn’t verify" in bridge.sent[-1].text
    assert "default prices" not in bridge.sent[-1].text
    assert not bridge.data_file
