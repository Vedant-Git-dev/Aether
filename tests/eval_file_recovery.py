"""Opt-in Gemini evaluation using synthetic documents, encrypted scratch storage and a local WhatsApp transport."""

import os

import pytest
from fakes import FakeEntities, FakeRegistry
from test_whatsapp_owner import chat as chat
from test_whatsapp_owner import incoming
from test_whatsapp_sync import link as link

from aether.agent.tools import register_native_tools
from aether.agent.traces import Traces
from aether.chat import ChatHistory
from aether.connectors.attachments import AttachmentProcessor
from aether.llm.embeddings import GeminiEmbedder
from aether.llm.gemini_provider import GeminiProvider
from aether.memory.access import at_revision
from aether.memory.storage import MemoryAccess
from aether.memory.vectors import VectorMemory
from aether.scope import upload_scope, use_scope

pytestmark = pytest.mark.integration
CASES = {
    "short": (
        "can you send me the timetable",
        ["Weekly class schedule | Group K7 | optics Mon 11:00 | calculus Thu 08:30"],
    ),
    "schedule": (
        "Please send me the timetable for group K7.",
        ["TIME TABLE | Group K7 | optics Mon 11:00 | calculus Thu 08:30"],
    ),
    "payroll": (
        "Send back my wage statement for Larch.",
        ["Larch | payroll record | Earnings 2500"],
    ),
    "linked": (
        "Send the original file from which you prepared my Juniper shipment.",
        ["Dispatch manifest | Lot RN-638 | Bay 4"],
    ),
    "correction": (
        "You have it. Check the source you used.",
        ["QX9 | goods manifest | 304 cartons"],
    ),
    "redelivery": (
        "You have it. Please send me that file.",
        ["QX9 | goods manifest | 304 cartons"],
    ),
    "missing": (
        "Where did you get the figures you used to plan the Vesper expedition? I want the original file.",
        [],
    ),
    "ambiguous": (
        "Can you send me the Willow itinerary?",
        ["Willow itinerary | Route via Bremen", "Willow itinerary | Route via Oslo"],
    ),
}


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-3.1-flash-lite"])
@pytest.mark.parametrize("case", CASES)
async def test_live_recovery(chat, db, model, case):
    key = os.environ["GEMINI_API_KEY"]
    provider = GeminiProvider.build(key, model)
    embedder = GeminiEmbedder.build(key)
    question, documents = CASES[case]
    wa, bridge, kit, _ = chat
    loop = kit.loop
    cipher = wa.store.cipher
    loop._events, loop._media = wa.sync.events, wa.sync.media
    loop.memory_access = MemoryAccess(db, cipher)
    loop._traces = Traces(db, cipher)
    loop._transcript = ChatHistory(db, cipher)

    loop._planner = provider
    loop._providers = FakeRegistry(provider)
    loop._attachments = AttachmentProcessor(loop._providers, loop._events, media=loop._media)
    vectors = VectorMemory(db, cipher, embedder)
    writer = VectorMemory(db, cipher, embedder)
    register_native_tools(
        registry=kit.tools,
        events=loop._events,
        entities=FakeEntities(),
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=loop._surfaces,
        capture_box=kit.capture_box,
        whatsapp=wa,
        transcript=loop._transcript,
        traces=loop._traces,
        media=loop._media,
        providers=loop._providers,
        vectors=vectors,
    )
    scope = loop._surfaces.endpoint(wa)
    with use_scope(scope), upload_scope(), at_revision(0):
        await loop._media.put(
            b"Unrelated earlier upload", filename="prior.txt", origin="whatsapp_upload"
        )
        for i, text in enumerate(documents + [f"Unrelated recipe number {n}" for n in range(24)]):
            filename = f"scan-{i}.txt"
            mid = (
                await loop._media.put(text.encode(), filename=filename, origin="whatsapp_upload")
            ).media_id
            item = await loop._events.ingest(
                source="whatsapp_upload",
                kind="shared_doc",
                owner_chat=True,
                payload={
                    "media_id": mid,
                    "text": text,
                    "filename": filename,
                    "source_message": str(i),
                },
                meta={"source_message": str(i), "memory_revision": 0},
                dedup_key=f"owner-upload:{i}",
            )
            if i <= len(documents):
                await writer.index_doc(
                    item.event_id, "whatsapp_upload", filename, [("page 1", text)]
                )
    await vectors.load_cache(max_chunks=1)
    home = scope.history_key(0)
    async with db.acquire() as conn, conn.transaction():
        for i in range(25):
            focus = {
                "question": "Prepare the Juniper shipment"
                if case == "linked" and not i
                else "Read this recipe",
                "files": [str(i + len(documents)) if i or case != "linked" else "0"],
                "subject": "",
                "clarification": False,
            }
            await loop._transcript._insert(
                conn, "whatsapp", "out", "", home, f"past-{i}", None, {"file_focus": focus}
            )
        if case in ("correction", "redelivery"):
            await loop._transcript._insert(
                conn,
                "whatsapp",
                "in",
                "Send the manifest you used to book freight QX9.",
                home,
                "earlier",
                None,
                {},
            )
            await loop._transcript._insert(
                conn,
                "whatsapp",
                "out",
                "I couldn't find it. I used default figures.",
                home,
                "earlier",
                None,
                {},
            )
    await wa.stop()
    await wa.resume_link()
    await wa.sync.receive(wa.access, incoming(wa, "request", question))
    await loop._tick()
    trace = (await loop._traces.recent(1))[0].payload
    calls = [(c["name"], c.get("status")) for c in trace["calls"]]
    reply = " ".join(x.text for x in bridge.sent)
    print(model, case, calls, reply, bytes(bridge.data_file), flush=True)
    assert calls and not trace.get("error")
    assert not kit.connector.sent
    if case == "correction":
        # Rechecking does not authorize repeating an earlier delivery.
        assert not bridge.data_file
        assert "304" in reply or "scan-0.txt" in reply
        assert "default figures" not in reply.lower()
        assert "manifest i used" not in reply.lower()
    elif len(documents) == 1:
        assert bridge.data_file == documents[0].encode()
    else:
        assert not bridge.data_file and reply
        if documents:
            assert "?" in reply
        else:
            assert ("media__find", "empty") in calls
