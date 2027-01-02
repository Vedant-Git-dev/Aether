"""Real decoder and PostgreSQL tests, without network credentials or model downloads."""

import base64
import io
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import av
import httpx
import pytest
from fastapi import FastAPI
from openpyxl import Workbook
from PIL import Image
from test_attachments import MINIMAL_PDF

from aether.api.routes import router
from aether.authz.audit import AuditLog
from aether.config import ContactsConfig, MediaConfig
from aether.connectors.base import InboundMessage
from aether.media.frames import LocalFrames
from aether.media.library import catalogue, index_next, link_old_sources
from aether.media.pieces import PIECE
from aether.media.reader import decode, document_parts, evidence
from aether.media.store import MediaStore
from aether.memory.access import LEGACY
from aether.memory.budget import DailyBudget
from aether.memory.crypto import Cipher, generate_key_b64
from aether.memory.events import EventStore
from aether.memory.indexes import MemoryIndex
from aether.memory.uploads import scoped_uploads, select_excerpts, source_message, visual_match
from aether.scope import RecallScope, upload_scope, use_scope


def test_color_needs_corroboration_and_never_replaces_a_filename():
    def image(name, color):
        return SimpleNamespace(
            kind="shared_image",
            payload={"filename": name, "colors": [color], "description": "Library receipt"},
        )

    first = image("old.png", "purple")
    second = image("new.png", "orange")
    rows = [first, second]
    assert visual_match(rows, "Which code is on the purple receipt?") is first
    assert not visual_match(rows, "What about purple flowers?")
    assert not visual_match(rows, "What about the purple receipt in new.png?")
    assert not visual_match(rows + [image("more.png", "purple")], "Which purple receipt?")


@pytest.mark.integration
async def test_legacy_colors_are_read_from_sealed_thumbnail_only_on_demand(db):
    store, access, budget = storage(db)
    events = EventStore(db, store._cipher, AuditLog(db), ContactsConfig())
    scope = RecallScope("telegram", "me", "account", "me", "live")
    image = io.BytesIO()
    Image.new("RGB", (64, 64), "purple").save(image, format="PNG")
    with use_scope(scope), upload_scope():
        mid = (await store.put(image.getvalue(), filename="old.png", origin="telegram")).media_id
        await events.ingest(
            source="telegram",
            kind="shared_image",
            owner_chat=True,
            payload={"media_id": mid, "filename": "old.png", "description": "Library receipt"},
            meta={"source_message": "5", "memory_revision": 0},
        )
        assert await index_next(store, access, budget)
        # Simulate a pre-colour report using the real encrypted thumbnail.
        aad = f"media_jobs:{mid}"
        report = store._cipher.decrypt_json(
            await db.fetchval("SELECT report_enc FROM media_jobs WHERE media_id=$1", mid), aad
        )
        assert report.pop("colors") == ["purple"]
        await db.execute(
            "UPDATE media_jobs SET report_enc=$2 WHERE media_id=$1",
            mid,
            store._cipher.encrypt_json(report, aad),
        )
        rows = await scoped_uploads(events, 0, question="purple receipt")
        assert rows[0].payload["colors"] == ["purple"]
        assert "colors" not in (await scoped_uploads(events, 0, question="receipt"))[0].payload


async def test_complete_document_and_specific_page():
    data = b"Introduction.\n" + b"something else\n" * 2500 + b"Settlement value: 4321"
    parts = await document_parts(data, "application/octet-stream", "report.txt")
    assert "4321" in evidence(parts, "What is the settlement value?")
    assert "4321" not in evidence(parts, "What is the introduction?")
    assert not evidence([("page 13", "unrelated")], "Check page 1")
    assert "hello world" in str(await document_parts(MINIMAL_PDF, "application/pdf", "x.pdf"))
    page = await decode(MINIMAL_PDF, "page", page=1)
    assert base64.b64decode(page["image"]).startswith(b"\xff\xd8")


async def test_real_workbook_addresses_and_calculations():
    book = Workbook()
    sheet = book.active
    sheet.title = "Costs"
    sheet.append(["Name", "Amount"])
    sheet.append(["Jane", 2.4])
    sheet.append(["Max", 3.1])
    sheet.append(["Formula", "=SUM(B2:B3)"])
    data = io.BytesIO()
    book.save(data)
    parts = await document_parts(data.getvalue(), "application/zip", "money.xlsx")
    assert ("Costs row 3", "A3 (Name): Max | B3 (Amount): 3.1") in parts
    assert "sum 5.5" in evidence(parts, "Total?")
    assert "=SUM(B2:B3)" in evidence(parts, "Formula?")


async def test_real_audio_and_sampled_video():
    data = io.BytesIO()
    with wave.open(data, "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", ""))
        out.writeframes(b"\x00\x00" * 16000)
    sound = await decode(data.getvalue(), "audio", mime="audio/wav", at=0)
    assert base64.b64decode(sound["audio"]).startswith(b"RIFF")
    video = io.BytesIO()
    with av.open(video, "w", format="mp4") as movie:
        stream = movie.add_stream("mpeg4", rate=4)
        stream.codec_context.width = 64
        stream.codec_context.height = 64
        for i in range(64):
            for packet in stream.encode(
                av.VideoFrame.from_image(
                    Image.new("RGB", (64, 64), "white" if 30 <= i < 34 else "black")
                )
            ):
                movie.mux(packet)
        for packet in stream.encode():
            movie.mux(packet)
    reader = LocalFrames()
    check = await reader.watch(video.getvalue(), "video/mp4", "test", at=8)
    assert 8 in [float(x) for x in check.frames]
    assert await reader.audio_track(video.getvalue(), "video/mp4") == b""


def storage(pool):
    cipher = Cipher.from_b64(generate_key_b64())
    return (
        MediaStore(pool, cipher, MediaConfig()),
        SimpleNamespace(read=AsyncMock(return_value=(0, LEGACY))),
        DailyBudget(None, 10**9, 1000),
    )


@pytest.mark.integration
async def test_library_ranges_visibility_and_cleanup(db):
    store, access, budget = storage(db)
    data = b"x" * (PIECE - 5) + b"boundary sample"
    mid = (await store.put(data, filename="demo.txt", origin="web")).media_id
    assert (await store.get(mid)).data == data
    assert await db.fetchval("SELECT count(*) FROM media_pieces") == 2
    assert await index_next(store, access, budget)
    assert not await index_next(store, access, budget)
    assert b"boundary sample" not in await db.fetchval(
        "SELECT body_enc FROM media_segments ORDER BY ordinal DESC LIMIT 1"
    )
    app = FastAPI()
    app.include_router(router)
    app.state.settings = SimpleNamespace(api_token="abc")
    app.state.memory_control = SimpleNamespace(access=access)
    app.state.media_store = store
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/api/library")).status_code == 401
        client.headers["x-aether-token"] = "abc"
        items = (await client.get("/api/library?q=sample")).json()
        assert len(items) == 1 and "sample" in items[0]["plain"]
        response = await client.get(
            f"/api/media/{mid}", headers={"Range": f"bytes={PIECE - 5}-{PIECE + 2}"}
        )
        assert response.status_code == 206 and response.content == b"boundary"
        assert (
            await client.get(f"/api/media/{mid}", headers={"Range": "bytes=-0"})
        ).status_code == 416
        assert (await client.post(f"/api/library/{mid}/keep")).status_code == 204
        assert not await store.manage(mid, "remove")
        assert await store.manage(mid, "unpin")
    await db.execute("DELETE FROM media_pieces WHERE ordinal=1")
    assert await store.get(mid) is None
    assert await store.manage(mid, "remove")
    for table in ("media_pieces", "media_segments", "media_jobs"):
        assert not await db.fetchval(f"SELECT count(*) FROM {table}")


@pytest.mark.integration
@pytest.mark.parametrize("channel", ["telegram", "whatsapp"])
async def test_old_file_scope_and_revision(db, channel):
    store, access, budget = storage(db)
    events = EventStore(db, store._cipher, AuditLog(db), ContactsConfig())
    home = RecallScope(channel, "me", "account", "me", "live", 1)
    source = "whatsapp_upload" if channel == "whatsapp" else channel
    with use_scope(home), upload_scope():
        mid = (
            await store.put(
                b"filler " * 4000 + b"azurite 12345", filename="notes.txt", origin=source
            )
        ).media_id
        for i in range(22):
            await events.ingest(
                source=source,
                kind="shared_doc",
                owner_chat=True,
                payload={
                    "text": "Preview",
                    "filename": "notes.txt" if not i else f"other-{i}.txt",
                    "caption": "private question",
                    "media_id": mid if not i else None,
                    "source_message": str(i),
                },
                meta={"source_message": str(i), "memory_revision": 0},
                dedup_key=f"doc-{i}",
            )
    await db.execute("DELETE FROM media_sources")
    await link_old_sources(events, budget)
    assert await db.fetchval("SELECT count(*) FROM media_sources") == 1
    assert await index_next(store, access, budget)
    with use_scope(home):
        rows = await scoped_uploads(events, 0, question="azurite")
        assert any("azurite" in row.payload["text"] for row in rows)
        assert not await scoped_uploads(events, 1, question="azurite")
    assert [item["id"] for item in await catalogue(store)] == [mid]
    summary, stream = await store.panel_original(mid)
    data = b"".join([part async for part in stream(0, summary.size)])
    assert data.endswith(b"azurite 12345")
    assert await store.get(mid) is None
    other = "whatsapp" if channel == "telegram" else "telegram"
    events._index = MemoryIndex()
    await events._index.rebuild(db, store._cipher)
    with use_scope(RecallScope(other, "peer", "bot", "peer", "live", 2)):
        assert (await store.get(mid)).data == data
        assert [item.media_id for item in await store.recent()] == [mid]
        assert await events.recent_uploads()
        rows = await scoped_uploads(events, 0, question="azurite")
        match = next(row for row in rows if "azurite" in row.payload["text"])
        assert source_message(match) != "0"
        assert "caption" not in match.payload
        request = InboundMessage(other, "owner", "Open notes.txt", "peer", message_id="0")
        selected = select_excerpts([match], request)
        assert selected.media_ids == {mid}
        assert channel in selected.prompt and "private question" not in selected.prompt
        assert not select_excerpts([match], request, missing=True).prompt
        restored = await scoped_uploads(events, 0, refs=selected.refs, question="and tomorrow?")
        assert match.id in {row.id for row in restored}
        assert not await scoped_uploads(events, 1, question="azurite")
    with use_scope(None):
        assert await store.get(mid) is None
        assert not await scoped_uploads(events, 0, question="azurite")
    with use_scope(RecallScope(channel, "other", "account", "other", "live", 1)):
        assert not await scoped_uploads(events, 0, question="azurite")


@pytest.mark.parametrize(
    "kind,field",
    [
        ("shared_doc", "text"),
        ("shared_image", "text_visible"),
        ("shared_audio", "transcript"),
        ("shared_video", "text_spoken"),
    ],
)
def test_personal_question_recovers_evidence_without_file_hint(kind, field):
    from datetime import UTC, datetime

    def record(mid, value, name="scan"):
        return SimpleNamespace(
            id=mid,
            source="telegram",
            kind=kind,
            meta={"source_message": str(mid)},
            occurred_at=datetime(2024, 1, mid, tzinfo=UTC),
            payload={"filename": name, "media_id": mid, field: [value]},
        )

    rows = [
        record(1, "a " * 9000 + "Locker: BX-051" + " b" * 9000),
        record(2, "Locker: CX-222"),
        record(3, "Other details", "locker"),
    ]
    message = InboundMessage("telegram", "me", "whats my locker no", "me", message_id="new")
    selected = select_excerpts(rows, message)
    assert selected.media_ids == {1, 2}
    assert "BX-051" in selected.prompt and "CX-222" in selected.prompt
    assert len(selected.prompt) < 8000
    assert not select_excerpts(rows[2:], message).prompt


@pytest.mark.integration
async def test_semantic_file_hit_requires_live_upload_and_revision(db):
    from datetime import UTC, datetime

    from test_native_tools import NativeKit

    from aether.memory.access import at_revision
    from aether.memory.vectors import MemoryHit
    from aether.origin import owner_message, use_origin

    store, _, _ = storage(db)
    events = EventStore(db, store._cipher, AuditLog(db), ContactsConfig())
    scope = RecallScope("telegram", "1", "bot", "1", "1")
    with use_scope(scope), use_origin(owner_message()):
        mid = (
            await store.put(b"Member ID: ZX-056", filename="scan.txt", origin="telegram")
        ).media_id
        item = await events.ingest(
            source="telegram",
            kind="shared_doc",
            owner_chat=True,
            payload={"filename": "scan.txt", "media_id": mid, "text": "Cover"},
            meta={"source_message": "older", "memory_revision": 0},
        )
        hit = MemoryHit(
            item.event_id,
            1,
            "telegram",
            "shared_doc",
            "scan.txt",
            "page 2",
            "Member ID: ZX-056",
            0.95,
            datetime.now(UTC),
        )
        vectors = SimpleNamespace(enabled=True, search=AsyncMock(return_value=[hit]))
        kit = NativeKit(events=events, media=store, vectors=vectors)
        query = {"match": "membership identifier"}
        with at_revision(0):
            result = await kit.run("find_media", query)
            assert "ZX-056" in result and f"media id {mid}" in result
        with at_revision(1):
            assert "ZX-056" not in await kit.run("find_media", query)
        await db.execute("DELETE FROM events WHERE id=$1", item.event_id)
        with at_revision(0):
            assert "ZX-056" not in await kit.run("find_media", query)


def test_same_heading_cannot_crowd_out_distinct_rows():
    parts = [(f"page {i}", "Roster | Number\n" + "line " * 230) for i in range(30)]
    for page, name in [(0, "Jamie"), (12, "River"), (23, "Clare"), (28, "Sky")]:
        parts[page] = (f"page {page}", parts[page][1] + name)
    excerpt = evidence(parts, "Roster numbers for Jamie, River, Clare and Sky")
    assert all(name in excerpt for name in ("Jamie", "River", "Clare", "Sky"))


def test_owner_row_preserves_conflicts_and_separate_field_values():
    from datetime import UTC, datetime

    request = InboundMessage(
        "telegram", "me", "What is my membership number?", "me", message_id="new"
    )
    row = SimpleNamespace(
        id=1,
        source="telegram",
        kind="shared_doc",
        meta={"source_message": "old"},
        occurred_at=datetime.now(UTC),
        payload={
            "filename": "record.pdf",
            "media_id": 7,
            "text": "Membership number\nMay Lake | 0056\nMay Lake | 0072\nLakes May | 9999",
        },
    )
    hit = select_excerpts([row], request, owner="May Lake")
    assert "0056" in hit.prompt and "0072" in hit.prompt and "9999" not in hit.prompt
    assert "multiple matching lines" in hit.prompt
    row.payload["text"] = "Name: May Lake\nClub: East\nMembership number: 0056"
    assert "0056" in select_excerpts([row], request, owner="May Lake").prompt
