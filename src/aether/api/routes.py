"""REST endpoints. `settings` and component instances are read from
`request.app.state`, which the lifespan in main.py populates before the
server accepts traffic. Everything except /healthz is token-guarded —
the panel sends its token with every call. The one other exception is
the workbench transfer pair: a runner holds a single-use, short-lived
URL whose unguessable token is the entire authentication, so those
routes (and only those) are open by design.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import re
import secrets
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .. import restart
from ..agent.settings import Directions
from ..agent.tools import describe_call, whatsapp_action, with_plain_event
from ..agent.traces import panel_payload
from ..apps_catalog import CATALOG, recipe_for
from ..config import is_legacy_composio_server
from ..connectors.whatsapp.pairing import PairError
from ..media.store import MediaStoreFull
from ..memory.access import MemoryPreferences
from ..memory.crypto import CryptoError
from ..memory.storage import OutputUnavailable
from ..memory.work import WorkChange
from ..origin import panel_action
from ..proactive import DONE
from ..proactive.attention import ReviewChange
from ..providers.types import ProviderError
from ..scope import AccessChanged, use_scope
from ..settings_catalog import ALL_FIELD_PATHS, credential_for, settings_feed
from ..whatsapp_identity import contact, phone
from ..workspace import SecretRejected, WorkspaceEntry, WorkspaceWriteError, parse_entries
from ..workspace.transfer import export_bundle, import_bundle

log = logging.getLogger("aether.api")


async def _no_memory_cache(request: Request, response: Response):
    if request.url.path.startswith(
        (
            "/api/memory",
            "/api/traces",
            "/api/profile",
            "/api/workspace",
            "/api/work",
            "/api/settings/responsibilities",
            "/api/proactive/tasks",
        )
    ):
        response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(_no_memory_cache)])

# a full-screen PNG is a few MB; anything past this is not a screenshot
MAX_CAPTURE_BYTES = 20 * 1024 * 1024

# hard cap for one panel list page
PANEL_PAGE_SIZE = 100


def _authorized(request: Request, token: str | None) -> bool:
    candidate = token or request.headers.get("x-aether-token", "")
    return bool(candidate) and hmac.compare_digest(candidate, request.app.state.settings.api_token)


def _page_limit(requested: int | None, default: int = 50) -> int:
    """One page's size, capped by the panel maximum."""
    return max(1, min(int(requested or default), PANEL_PAGE_SIZE))


def _conditional(request: Request, etag: str) -> Response | None:
    """A 304 with no body when the caller already has this exact list."""
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return None


class DecisionBody(BaseModel):
    reference: str = ""
    decision: str  # "approve" | "deny"


class TaskVerdictBody(BaseModel):
    reference: str = ""
    verdict: str  # "approve" | "revise" | "discard"


class ProfileConfirmBody(BaseModel):
    ids: list[str]  # the pending entries one "yes" covers, panel-side


class PersonalityBody(BaseModel):
    text: str


class WorkspaceTextBody(BaseModel):
    text: str


class WorkspaceExportBody(BaseModel):
    passphrase: str


class WorkspaceImportBody(BaseModel):
    passphrase: str
    bundle: str  # base64 of the exported bytes


class ContactBody(BaseModel):
    platform: str = "*"  # "*" matches the handle on any platform
    handle: str = ""


class ContactModeBody(BaseModel):
    mode: str = ""  # "enforce" | "off" — checked by hand for a plain 400


class SettingsValueBody(BaseModel):
    value: Any = None  # a choice/string/number/bool, or None to clear


class CredentialBody(BaseModel):
    value: str = ""  # the pasted secret — consumed here, never echoed


class MemoryForgetBody(BaseModel):
    kind: str  # "event" | "fact" | "commitment" | "summary"
    id: int


@router.post("/api/screen-capture", status_code=202)
async def screen_capture(
    request: Request,
    token: str | None = None,
) -> dict:
    """The companion's upload point. Perception-only: the screenshot becomes
    a described, encrypted memory event — no action tools come from it."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    screen_vision = getattr(request.app.state, "screen_vision", None)
    if screen_vision is None:
        raise HTTPException(
            status_code=503,
            detail="screen vision is not configured (no vision-capable provider)",
        )
    # FastAPI file parameters parse before the handler, spilling larger
    # multipart bodies to disk before we can authorize or cap the stream.
    # Bound the whole request including the note and multipart overhead.
    maximum = MAX_CAPTURE_BYTES + (1 << 20)

    async def bounded_body():
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > maximum:
                raise MultiPartException("capture too large")
            yield chunk

    parser = MultiPartParser(request.headers, bounded_body(), max_files=1, max_fields=1)
    # Starlette renamed the spool threshold in 0.46.
    parser.spool_max_size = parser.max_file_size = maximum
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        if exc.message == "capture too large":
            raise HTTPException(status_code=413, detail="screenshot too large") from None
        raise HTTPException(status_code=400, detail="invalid screenshot upload") from None
    try:
        file = form.get("file")
        note = form.get("note", "")
        if not isinstance(file, UploadFile) or not isinstance(note, str):
            raise HTTPException(status_code=422, detail="expected a screenshot and optional note")
        png = await file.read(MAX_CAPTURE_BYTES + 1)
    finally:
        await form.close()
    if len(png) > MAX_CAPTURE_BYTES:
        raise HTTPException(status_code=413, detail="screenshot too large")
    if not png:
        raise HTTPException(status_code=400, detail="empty upload")
    try:
        result = await screen_vision.record(png, note)
    except MediaStoreFull:
        raise HTTPException(
            status_code=507, detail="File storage is full. Free space and resend the screenshot."
        ) from None
    if result is None:  # defensive — record() only returns None pre-check
        raise HTTPException(status_code=503, detail="no vision provider")
    # fresh eyes for the agent: wake the loop so the capture is observed now
    agent = getattr(request.app.state, "agent", None)
    if agent is not None:
        agent.notify()
    return {"stored": result.stored, "reason": result.reason, "event_id": result.event_id}


@router.get("/api/screen-request")
async def take_screen_request(request: Request, token: str | None = None) -> dict:
    """The companion's poll: is the agent asking for a screenshot? Consumes
    the request (one capture per ask)."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    box = getattr(request.app.state, "capture_box", None)
    if box is None:
        raise HTTPException(status_code=503, detail="capture requests not wired")
    note = box.take()
    if note is None:
        # nothing asked for — poll again. The dict annotation is FastAPI's
        # response model; the 204 is the one place the two disagree.
        return Response(status_code=204)  # type: ignore[return-value] later
    return {"note": note}


# -- stored media: served to the panel, uploaded from it ------------------------
#
# Serving hardening: the Content-Type comes only from the type sniffed at
# ingest — a declared MIME never reaches a response header. Only the
# panel-renderable types keep their sniffed type and serve inline; every
# other sniffed type is a download. nosniff plus a sandboxing CSP back the
# sniffing up for polyglot files (a valid PNG header around an HTML body
# can never execute in the panel's origin, and media elements run no
# script from media content anyway).
_INLINE_MEDIA_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "video/mp4",
        "video/webm",
        "audio/mpeg",
        "audio/ogg",
    }
)


@router.get("/api/library")
async def library(
    request: Request,
    response: Response,
    q: str = "",
    kind: str = "",
    similar: int | None = None,
    offset: int = 0,
):

    if not _authorized(request, None):
        raise HTTPException(401, "Please connect to Aether.")
    response.headers["Cache-Control"] = "no-store"
    access = request.app.state.memory_control.access
    rev, prefs = await access.read()
    if prefs.restricted:
        raise HTTPException(403, "Your current memory settings pause the file library.")
    items = await request.app.state.media_store.catalogue(q[:300], kind, similar, max(0, offset))
    if (rev, prefs) != await access.read():
        raise HTTPException(403, "Your memory settings changed. Please reload.")
    return items


@router.post("/api/library/{media_id}/{action}")
async def manage_file(request: Request, media_id: int, action: str):
    if not _authorized(request, None):
        raise HTTPException(401, "Please connect to Aether.")
    _, prefs = await request.app.state.memory_control.access.read()
    if prefs.restricted or not await request.app.state.media_store.manage(media_id, action):
        raise HTTPException(
            409,
            "This file is unavailable or still needed. Check your memory settings, saved messages and pending tasks.",
        )
    return Response(status_code=204)


@router.get("/api/media/{media_id}")
async def get_media(request: Request, media_id: int, token: str | None = None) -> Response:
    """One stored file, for the panel to render. A gone blob is the same
    plain note every consumer degrades to — 404, not a broken element."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    store = getattr(request.app.state, "media_store", None)
    stream = None
    if hasattr(store, "panel_original"):
        record, stream = await store.panel_original(media_id) or (None, None)
    else:
        record = await store.get(media_id) if store is not None else None
    if record is None:
        raise HTTPException(status_code=404, detail="that file is no longer stored")
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Cache-Control": "no-store",
    }
    mime = record.media_type
    if mime not in _INLINE_MEDIA_TYPES:
        mime = "application/octet-stream"
        name = re.sub(r"[^ -!#-~]", "", record.filename).replace(chr(92), "") or "file"
        headers["Content-Disposition"] = f'attachment; filename="{name}"'
    if not stream:
        return Response(content=record.data, media_type=mime, headers=headers)
    size = record.size
    start, stop = 0, size
    headers["Accept-Ranges"] = "bytes"
    status = 200
    if requested := request.headers.get("range"):
        match = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", requested)
        if match and any(match.groups()):
            start = int(match[1]) if match[1] else max(0, size - int(match[2]))
            if match[1] and match[2]:
                stop = min(stop, int(match[2]) + 1)
        else:
            start = size
        if start >= stop:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        status = 206
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
    headers["Content-Length"] = str(stop - start)
    return StreamingResponse(
        stream(start, stop), status_code=status, media_type=mime, headers=headers
    )


def _card_key(request: Request) -> bytes:
    state = request.app.state
    if not hasattr(state, "card_key"):
        state.card_key = secrets.token_bytes()
    return state.card_key


def _actions(request: Request, kind: str, row: Any, options: list[str]) -> dict[str, str]:
    details = (
        [row.tool_name, row.params, row.expires_at.isoformat(), row.review]
        if kind == "approval"
        else [row.plan, row.result]
    )
    if kind == "approval" and not row.review:
        options = ["deny"]
    card = [kind, row.id, row.created_at.isoformat(), details]
    return {
        verb: hmac.digest(
            _card_key(request), json.dumps([card, verb], sort_keys=True).encode(), "sha256"
        ).hex()
        for verb in options
    }


def _check_action(actions: dict[str, str], verb: str, reference: str) -> None:
    if verb not in actions or not hmac.compare_digest(actions[verb].encode(), reference.encode()):
        raise HTTPException(
            status_code=409, detail="Refresh the panel and review this request again."
        )


def _review_fields(approval):
    fields = (approval.review or {}).get("fields", approval.params)
    if not isinstance(fields, dict):
        return fields
    nested = fields.get("WhatsApp message")
    target = (
        nested
        if isinstance(nested, dict)
        else fields
        if whatsapp_action(approval.tool_name)
        else {}
    )
    if "file_type" not in target:
        return fields
    kind = target["file_type"]
    label = {
        "application/pdf": "PDF document",
        "application/zip": "ZIP archive",
        "image/jpeg": "JPEG image",
        "image/png": "PNG image",
        "image/gif": "GIF image",
        "image/webp": "WebP image",
        "video/mp4": "MP4 video",
        "video/webm": "WebM video",
        "audio/ogg": "Ogg audio",
        "audio/mpeg": "MP3 audio",
    }.get(kind, "File")
    readable = {**target, "file_type": label}
    return readable if target is fields else {**fields, "WhatsApp message": readable}


@router.get("/api/approvals")
async def list_approvals(
    request: Request,
    response: Response,
    limit: int = 50,
    offset: int = 0,
    token: str | None = None,
) -> Any:
    """Pending approvals for the web panel — the same rows the chat
    surfaces show buttons for. Paginated, capped, and revalidated by ETag."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    approvals = request.app.state.approvals
    page = _page_limit(limit)
    pending = await approvals.list_pending(limit=page, offset=offset)
    actions = {a.id: _actions(request, "approval", a, ["approve", "deny"]) for a in pending}
    tag = hmac.digest(_card_key(request), json.dumps(actions).encode(), "sha256").hex()
    etag = f'W/"approvals-{tag}-{offset}"'
    if (not_modified := _conditional(request, etag)) is not None:
        return not_modified
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return {
        "pending": [
            {
                "id": a.id,
                "actions": actions[a.id],
                "tool_name": a.tool_name,
                "params": _review_fields(a),
                # why the gate parked it — the card's plain-language reason
                "rules_matched": a.rules_matched,
                "note": a.note,
                "created_at": a.created_at.isoformat(),
                "expires_at": a.expires_at.isoformat(),
            }
            for a in pending
        ]
    }


@router.post("/api/approvals/{approval_id}/decide")
async def decide_approval(
    approval_id: int, body: DecisionBody, request: Request, token: str | None = None
) -> dict:
    """The web panel's approve/deny buttons — the same path a chat-surface
    tap takes: decide, then run a freshly approved call."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    agent = getattr(request.app.state, "agent", None)
    if agent is None:
        raise HTTPException(status_code=503, detail="agent loop is not running")
    if body.decision not in ("approve", "deny"):
        raise HTTPException(status_code=400, detail="unknown decision")
    approval = await request.app.state.approvals.get(approval_id)
    if approval is None:
        return {"ok": False, "reason": "already decided or expired"}
    _check_action(
        _actions(request, "approval", approval, ["approve", "deny"]), body.decision, body.reference
    )
    try:
        approval = await agent.decide(approval_id, body.decision)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if approval is None:
        return {"ok": False, "reason": "already decided or expired"}
    if approval.status == "failed":
        return {"ok": False, "reason": "The action couldn't run. Please request a new review."}
    return {"ok": True, "status": approval.status}


def _event_payload(event):
    if event.source != "agent" or not event.payload.get("tool"):
        return event.payload
    return {"plain": with_plain_event(event.payload, kind=event.kind)["plain"]}


@router.get("/api/events")
async def events_feed(
    request: Request,
    response: Response,
    limit: int = 50,
    offset: int = 0,
    token: str | None = None,
) -> Any:
    """The newest events, decrypted for the owner's eyes only."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    page = _page_limit(limit)
    events = await request.app.state.events.recent(limit=page, offset=offset)
    etag = f'W/"events-{max((e.id for e in events), default=0)}-{len(events)}-{offset}"'
    if (not_modified := _conditional(request, etag)) is not None:
        return not_modified
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return {
        "events": [
            {
                "id": e.id,
                "source": e.source,
                "kind": e.kind,
                "at": e.occurred_at.isoformat(),
                "salience": e.salience_score,
                "memorable": e.memorable,
                "payload": _event_payload(e),
            }
            for e in events  # recent() is newest first — the feed's order
        ]
    }


_BUILTIN_RULES = [
    {
        "id": "builtin:panel-only",
        "decision": "deny",
        "description": "Only the owner can change settings in the panel.",
    },
    {
        "id": "builtin:walk-connect",
        "decision": "allow",
        "description": "The owner can connect an app through guided setup.",
    },
    {
        "id": "builtin:internal",
        "decision": "allow",
        "description": "Aether's own memory, scheduling, capture-request, and web-chat "
        "tools — they only ever touch Aether's own state.",
    },
    {
        "id": "builtin:risky",
        "decision": "require_approval",
        "description": "Verbs that reach an external system or are hard to undo: send, "
        "reply, forward, post, publish, delete, remove, cancel, pay, transfer, "
        "invite, book, create.",
    },
    {
        "id": "builtin:read-only",
        "decision": "allow",
        "description": "Observation verbs: list, search, get, read, fetch, find, query.",
    },
    {
        "id": "default:fail-safe",
        "decision": "require_approval",
        "description": "Anything that matches none of the above — an unknown tool can "
        "never run silently.",
    },
]


@router.get("/api/policy")
async def policy_feed(request: Request, token: str | None = None) -> dict:
    """Read-only view of the authorization policy: the user's own rules from
    config.yaml (evaluated first, in order) followed by the built-in ladder
    every call falls through to. No edit path — config.yaml is the source
    of truth."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    authz = request.app.state.config.authz
    return {
        "rules": [
            {
                "tool_pattern": r.tool_pattern,
                "param_pattern": r.param_pattern,
                "decision": r.decision,
                "note": r.note,
            }
            for r in authz.rules
        ],
        "builtin_rules": _BUILTIN_RULES,
        "approval_ttl_hours": authz.approval_ttl_hours,
    }


@router.get("/api/config")
async def config_feed(request: Request, token: str | None = None) -> dict:
    """Read-only: the live configuration (config.yaml merged with chat-made
    overrides) plus the override rows themselves. No edit path — changes
    come from chat (/config) through the same approval gate as every other
    tool call, never from the panel."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    manager = getattr(request.app.state, "config_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="config management is not wired")
    return await manager.effective()


# -- the contact allowlist: the panel's one config edit surface ------------------
#
# Who may reach Aether is the one setting the panel writes directly — the
# owner tapping their own authenticated panel IS the approval. Every write
# still lands through the ConfigManager (validated, persisted, live on the
# next message) and leaves an audit row, so the list can never drift from
# what chat's /config would have produced.


def _whatsapp(request):
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to the panel first.")
    connector = getattr(request.app.state, "whatsapp", None)
    if connector is None:
        raise HTTPException(503, "WhatsApp is unavailable.")
    return connector


async def _wa_result(operation):
    try:
        return await operation
    except PairError as error:
        raise HTTPException(409, str(error)) from None
    except Exception:
        raise HTTPException(
            409, "WhatsApp couldn't finish this request. Check the link and try again."
        ) from None


async def _wa_audit(request, action):
    audit = getattr(request.app.state, "audit", None)
    if audit:
        await audit.append(
            actor="owner",
            tool_name="set_config",
            decision="allow",
            params={"path": "messaging.whatsapp.enabled", "op": "set"},
            outcome=action,
        )


@router.get("/api/whatsapp")
async def whatsapp_status(request: Request, response: Response):
    wa = _whatsapp(request)
    response.headers["Cache-Control"] = "no-store"
    return {**wa.summary(), "linked": await _wa_result(wa.store.linked())}


@router.get("/api/whatsapp/history")
async def whatsapp_history(request: Request, response: Response):
    wa = _whatsapp(request)
    response.headers["Cache-Control"] = "no-store"
    return await _wa_result(wa.sync.history()) if wa.sync else []


@router.delete("/api/whatsapp/history/{token}")
async def whatsapp_delete_history(token: str, request: Request):
    wa = _whatsapp(request)
    if not wa.sync or len(token) != 64:
        raise HTTPException(404, "That history is unavailable.")
    await _invalidate_memory(request)
    deleted = await _wa_result(wa.sync.delete(token))
    if not deleted:
        raise HTTPException(404, "That history is unavailable.")
    if audit := getattr(request.app.state, "audit", None):
        await audit.append(
            actor="owner",
            tool_name="memory_forget",
            decision="allow",
            params={},
            outcome="Deleted WhatsApp history",
        )
    return {"deleted": deleted}


@router.post("/api/whatsapp/pair")
async def whatsapp_pair(request: Request, response: Response):
    wa = _whatsapp(request)
    response.headers["Cache-Control"] = "no-store"
    body = await _wa_result(request.json())
    if not isinstance(body, dict) or set(body) - {"mode", "owner"}:
        raise HTTPException(400, "Choose the WhatsApp account type.")
    return await _wa_result(wa.pairing.start(body.get("mode"), body.get("owner", "")))


async def _pair_step(request, response, attempt, action):
    wa = _whatsapp(request)
    response.headers["Cache-Control"] = "no-store"
    result = await _wa_result(
        wa.pairing.step(attempt, request.headers.get("x-aether-attempt", ""), action)
    )
    if result.get("linked"):
        await wa.resume_link()
        await _panel_config_write(request, op="set", path="messaging.whatsapp.enabled", value=True)
    return result


@router.get("/api/whatsapp/pair/{attempt}")
async def whatsapp_progress(attempt: str, request: Request, response: Response):
    return await _pair_step(request, response, attempt, "poll")


@router.post("/api/whatsapp/pair/{attempt}/confirm")
async def whatsapp_confirm(attempt: str, request: Request, response: Response):
    return await _pair_step(request, response, attempt, "confirm")


@router.delete("/api/whatsapp/pair/{attempt}")
async def whatsapp_cancel(attempt: str, request: Request, response: Response):
    return await _pair_step(request, response, attempt, "cancel")


@router.delete("/api/whatsapp")
async def whatsapp_disconnect(request: Request):
    wa = _whatsapp(request)
    await _invalidate_memory(request)
    confirmed = await _wa_result(wa.disconnect())
    await _panel_config_write(request, op="set", path="messaging.whatsapp.enabled", value=False)
    return {"logged_out": confirmed}


@router.get("/api/whatsapp/contacts")
async def whatsapp_contacts(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await _wa_result(_whatsapp(request).contacts(include_chats=True))


@router.get("/api/whatsapp/groups")
async def whatsapp_groups(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await _wa_result(_whatsapp(request).groups())


@router.post("/api/whatsapp/access")
async def whatsapp_access(request: Request):
    wa = _whatsapp(request)
    body = await _wa_result(request.json())
    if not isinstance(body, dict) or type(body.get("generation")) is not int:
        raise HTTPException(400, "Review the linked account first.")
    await _wa_result(wa.refresh_scope(confirm=body["generation"]))
    await _wa_audit(request, "Confirmed WhatsApp chat access")
    return await _contacts_state(request)


async def _contacts_state(request: Request) -> dict:
    """The live contacts config, plus the per-app view the page renders:
    one entry per app that is connected (a direct provider or an enabled
    messaging toggle) or that carries its own list or switch. Each app's
    shown list merges its own slice with any same-platform strays from the
    cross-app bucket, every entry tagged with the list it lives in so
    Remove targets the right one."""
    contacts = request.app.state.config.contacts
    # connected apps: the direct providers plus the enabled messaging
    # toggles; an app with its own list or switch shows even when
    # disconnected, so nothing configured hides
    connected: set[str] = set()
    runtime = getattr(request.app.state, "provider_runtime", None)
    if runtime is not None:
        try:
            feed = await runtime.feed()
        except Exception:
            log.exception("reading direct provider connections failed")
            feed = {"apps": []}
        for app in feed.get("apps", []):
            key = str(app.get("key", "")).lower()
            if app.get("status") == "active" and key in type(contacts).model_fields:
                connected.add(key)
    messaging = request.app.state.config.messaging
    if messaging.telegram.enabled:
        connected.add("telegram")

    apps: list[dict] = []
    wa = getattr(request.app.state, "whatsapp", None)
    if wa and wa.summary()["account"]:
        connected.add("whatsapp")
    for key in ("gmail", "telegram", "whatsapp"):
        section = getattr(contacts, key)
        if key not in connected and section.mode is None and not section.allowlist:
            continue
        entries = [
            {"platform": r.platform, "handle": r.handle, "list": "app"} for r in section.allowlist
        ] + [
            {"platform": r.platform, "handle": r.handle, "list": "any"}
            for r in contacts.allowlist
            if r.platform == key
        ]
        extra = {}
        if key == "whatsapp" and wa:
            extra = wa.summary()
            extra["account_mode"] = extra.pop("mode")
            entries += [
                {"platform": "*", "handle": r.handle, "list": "any"}
                for r in contacts.allowlist
                if r.platform == "*" and phone(r.handle)
            ]
        apps.append(
            {
                **extra,
                "key": key,
                "connected": key in connected,
                "mode": section.mode,
                "allowlist": entries,
            }
        )
    return {
        "mode": contacts.mode,
        "allowlist": [{"platform": r.platform, "handle": r.handle} for r in contacts.allowlist],
        "apps": apps,
    }


async def _panel_config_write(
    request: Request,
    *,
    op: str,
    path: str,
    value: Any,
    refresh=None,
) -> tuple[str, dict]:
    """One owner-made config change from the panel: refuse with plain words
    when the manager won't take it, record the landing in the audit chain,
    and answer with the manager's reply plus the fresh state (whose builder
    the caller picks) so the page updates in one round-trip."""
    manager = getattr(request.app.state, "config_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="config management is not wired")
    ok, note = await manager.set_verdict(op=op, path=path, value=value, source="panel")
    if not ok:
        raise HTTPException(status_code=400, detail=note)
    audit = getattr(request.app.state, "audit", None)
    if audit is not None:
        await audit.append(
            actor="owner",
            tool_name="set_config",
            decision="allow",
            params={"path": path, "op": op},
            outcome="changed from the panel",
        )
    if refresh is None:
        refresh = _contacts_state
    return note, await refresh(request)


@router.get("/api/contacts")
async def contacts_feed(request: Request, token: str | None = None) -> dict:
    """The live allowlist and its mode — the same list chat's /config edits,
    read here for the Contacts page."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    return await _contacts_state(request)


@router.post("/api/contacts/allowlist")
async def add_contact(body: ContactBody, request: Request, token: str | None = None) -> dict:
    """Allow one more person — the same write '/config add
    contacts.allowlist' makes, just typed into the panel."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    handle = body.handle.strip()
    if not handle:
        raise HTTPException(status_code=400, detail="an allowlist entry needs a handle")
    _, state = await _panel_config_write(
        request,
        op="add",
        path="contacts.allowlist",
        value={"platform": body.platform.strip() or "*", "handle": handle},
    )
    return state


@router.delete("/api/contacts/allowlist")
async def remove_contact(body: ContactBody, request: Request, token: str | None = None) -> dict:
    """Take one person off the list — the platform and handle must name the
    exact entry shown, the same way '/config remove' does."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    _, state = await _panel_config_write(
        request,
        op="remove",
        path="contacts.allowlist",
        value={"platform": body.platform.strip() or "*", "handle": body.handle.strip()},
    )
    return state


@router.put("/api/contacts/mode")
async def set_contacts_mode(
    body: ContactModeBody, request: Request, token: str | None = None
) -> dict:
    """Switch between 'only the allowlist' (enforce) and 'everyone' (off) —
    applies to the next message Aether sees, exactly as the chat path does."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    if body.mode not in ("enforce", "off"):
        raise HTTPException(status_code=400, detail="it must be one of: enforce, off")
    _, state = await _panel_config_write(request, op="set", path="contacts.mode", value=body.mode)
    return state


def _app_contacts_path(key: str, setting: str) -> str:
    """The manager path for one app's own slice — the key must name an app
    the config model knows, so a stranger in the URL can't mint paths."""
    if key.lower() not in ("gmail", "telegram", "whatsapp"):
        raise HTTPException(status_code=404, detail="no app with its own allowlist is named that")
    return f"contacts.{key.lower()}.{setting}"


@router.put("/api/contacts/apps/{key}/mode")
async def set_app_contacts_mode(
    key: str, body: ContactModeBody, request: Request, token: str | None = None
) -> dict:
    """One app's own switch: 'only its list' (enforce), 'everyone' (off), or
    'default' — back to following the section default, the same reset
    '/config reset contacts.gmail.mode' makes."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    path = _app_contacts_path(key, "mode")
    if body.mode == "default":
        _, state = await _panel_config_write(request, op="reset", path=path, value=None)
        return state
    if body.mode not in ("enforce", "off"):
        raise HTTPException(status_code=400, detail="it must be one of: enforce, off, default")
    _, state = await _panel_config_write(request, op="set", path=path, value=body.mode)
    return state


@router.post("/api/contacts/apps/{key}/allowlist")
async def add_app_contact(
    key: str, body: ContactBody, request: Request, token: str | None = None
) -> dict:
    """Allow one more person on this app's own list — the card fixes the
    platform, so only the handle is typed."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    handle = body.handle.strip()
    if not handle:
        raise HTTPException(status_code=400, detail="an allowlist entry needs a handle")
    if key.lower() == "whatsapp":
        wa = _whatsapp(request)
        if handle.startswith("group-"):
            if not any(g["handle"] == handle for g in await _wa_result(wa.groups())):
                raise HTTPException(400, "Choose a group you belong to.")
        elif handle := contact(handle):
            await _wa_result(wa.verify_handle(handle))
        else:
            raise HTTPException(400, "Enter a full number starting with + and the country code.")
    _, state = await _panel_config_write(
        request,
        op="add",
        path=_app_contacts_path(key, "allowlist"),
        value={"platform": key.lower(), "handle": handle},
    )
    return state


@router.delete("/api/contacts/apps/{key}/allowlist")
async def remove_app_contact(
    key: str, body: ContactBody, request: Request, token: str | None = None
) -> dict:
    """Take one person off this app's own list — the entry must live in
    this app's slice, exactly as the card showed it."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    # the entry's own platform as the card showed it; the app key is the
    # fallback so a starry default can't miss the slice the row lives in
    platform = body.platform.strip()
    _, state = await _panel_config_write(
        request,
        op="remove",
        path=_app_contacts_path(key, "allowlist"),
        value={
            "platform": platform if platform not in ("", "*") else key.lower(),
            "handle": body.handle.strip(),
        },
    )
    return state


# -- the editable settings surface: the whole config through one gate ------------
#
# Everything the Settings page can change flows through ConfigManager —
# the same validation, persistence, live-apply and audit trail chat's
# /config uses — so the two entry points can never drift. Credentials are
# the one thing the manager doesn't hold: they go straight to the
# encrypted store, by name only, exactly as a chat paste does.


async def _settings_state(request: Request) -> dict:
    """The editable feed: the catalog's groups over the live config, every
    field with its effective value, plus the credential paste fields with
    their set flags — names only, values never ride back out."""
    manager = getattr(request.app.state, "config_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="config management is not wired")
    effective = await manager.effective()
    changed = {row["path"] for row in effective.get("overrides", [])}
    resolver = getattr(request.app.state, "resolver", None)
    known = await resolver.known_names() if resolver is not None else set()
    return settings_feed(
        request.app.state.config, changed, known, getattr(manager, "pending_owners", None)
    )


def _known_setting(path: str) -> None:
    """The path must name a field the catalog knows — a stranger in the URL
    can't mint a ConfigManager path the page never offered. Checked against
    the static catalog, not a freshly rebuilt feed — the live feed only
    needs building once, after the write, for the response."""
    if path not in ALL_FIELD_PATHS:
        raise HTTPException(status_code=404, detail="that isn't a setting the page knows")


@router.get("/api/settings/fields")
async def settings_fields(request: Request, token: str | None = None) -> dict:
    """Everything editable, grouped, with the right control per kind and
    the plain-words note for when each change bites."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    return await _settings_state(request)


@router.put("/api/settings/fields/{path}")
async def set_setting(
    path: str, body: SettingsValueBody, request: Request, token: str | None = None
) -> dict:
    """One setting saved — validated and live-applied by the manager, whose
    plain reply (the restart words for a model change, the when-it-bites
    note otherwise) rides back as the page's toast."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    _known_setting(path)
    reply, feed = await _panel_config_write(
        request, op="set", path=path, value=body.value, refresh=_settings_state
    )
    return {"reply": reply, "feed": feed}


@router.delete("/api/settings/fields/{path}")
async def reset_setting(path: str, request: Request, token: str | None = None) -> dict:
    """One setting back to what config.yaml says — the same reset chat's
    '/config reset' makes."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    _known_setting(path)
    reply, feed = await _panel_config_write(
        request, op="reset", path=path, value=None, refresh=_settings_state
    )
    return {"reply": reply, "feed": feed}


@router.get("/api/settings/models")
async def settings_models(
    request: Request, token: str | None = None, refresh: bool = False
) -> dict:
    """The models each configured key can reach, grouped by provider —
    what the Settings page's model dropdowns render. Fetched live from
    the providers' own model lists (cached by key until the key changes
    or a refresh is asked for); one provider that doesn't answer is an
    inline note on its group, never a broken whole. A key's value never
    rides anywhere: the feed carries provider names, model ids, and
    plain-words errors only."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    catalog = getattr(request.app.state, "model_catalog", None)
    if catalog is None:
        raise HTTPException(status_code=503, detail="the model catalog is not wired")
    return await catalog.feed(refresh=refresh)


@router.put("/api/settings/credentials/{name}")
async def set_credential(
    name: str, body: CredentialBody, request: Request, token: str | None = None
) -> dict:
    """One pasted credential into the encrypted store — write-only: the
    value is consumed here, never echoed, never audited, never logged. When
    it belongs to an enabled chat surface, the same-value toggle write that
    follows is what makes the surface reconnect with the fresh token now
    (the manager's connector diff reads tokens on every write). A provider
    key is read when the LLM layer is built, so a paste arms the same
    graceful restart a model change does — the fresh boot asks the resolver
    and the key is live."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    spec = credential_for(name)
    if spec is None:
        raise HTTPException(status_code=404, detail="no credential is named that")
    secrets = getattr(request.app.state, "secrets", None)
    if secrets is None:
        raise HTTPException(status_code=503, detail="the secret store is not wired")
    value = body.value.strip()
    if not value:
        raise HTTPException(status_code=400, detail="paste a value first")
    await secrets.set(name, value)
    audit = getattr(request.app.state, "audit", None)
    if audit is not None:
        # the chat paste's exact discipline: the name only, never the value
        await audit.append(
            actor="owner",
            tool_name="store_app_secret",
            decision="allow",
            rules_matched="builtin:internal",
            params={"name": name},
            outcome="stored encrypted — value never recorded",
        )
    if spec.platform:
        toggle = getattr(request.app.state.config.messaging, spec.platform, None)
        if toggle is not None and toggle.enabled:
            # no audit row for this one — the paste above is the record
            manager = getattr(request.app.state, "config_manager", None)
            if manager is not None:
                await manager.set_verdict(
                    op="set",
                    path=f"messaging.{spec.platform}.enabled",
                    value=True,
                    source="panel",
                )
    feed = await _settings_state(request)
    if spec.llm_key and restart.request():
        # the response is still the fresh feed; the extra note is what the
        # page's toast says instead of the bare "stored" — the window
        # where the saved key has not loaded yet is visible, not mysterious
        feed["reply"] = "stored — restarting myself to put it to work, back in a few seconds"
    return feed


@router.get("/api/settings/personality")
async def get_personality(request: Request, token: str | None = None) -> dict:
    """The owner's custom behavior instructions — appended to the real
    system prompt on every turn, not cosmetic."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    agent_settings = getattr(request.app.state, "agent_settings", None)
    if agent_settings is None:
        raise HTTPException(status_code=503, detail="agent settings store is not wired")
    return {"text": await agent_settings.get_personality()}


@router.put("/api/settings/personality")
async def set_personality(
    body: PersonalityBody, request: Request, token: str | None = None
) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    agent_settings = getattr(request.app.state, "agent_settings", None)
    if agent_settings is None:
        raise HTTPException(status_code=503, detail="agent settings store is not wired")
    await _invalidate_memory(request)
    saved = await agent_settings.set_personality(body.text)
    return {"ok": True, "text": saved}


@router.get("/api/settings/responsibilities")
async def get_responsibilities(request: Request, token: str | None = None) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    state = request.app.state
    settings = getattr(state, "agent_settings", None)
    if not settings or not hasattr(settings, "responsibilities"):
        raise HTTPException(status_code=503, detail="Ongoing responsibilities are unavailable.")
    config = state.config.proactive
    surfaces = getattr(state, "surfaces", None)
    return {
        "items": (await settings.responsibilities()).items,
        "channels": sorted(surfaces.draft_channels().values()) if surfaces else [],
        "enabled": config.enabled and "preparation" in config.skills,
        "task_limit": config.max_tasks_per_day,
        "notice_limit": config.notify_daily_cap,
        "interval_minutes": config.interval_minutes,
    }


@router.put("/api/settings/responsibilities")
async def put_responsibilities(
    body: Directions, request: Request, token: str | None = None
) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    settings = getattr(request.app.state, "agent_settings", None)
    if not settings or not hasattr(settings, "set_responsibilities"):
        raise HTTPException(status_code=503, detail="Ongoing responsibilities are unavailable.")
    await settings.set_responsibilities(body)
    return await get_responsibilities(request, token)


@router.get("/api/settings/apps")
async def apps_feed(request: Request, token: str | None = None) -> dict:
    """Read-only view of what's actually connected: the native messaging
    toggles (and whether each one's keys are in place), the MCP servers
    with their live connection state, screen-vision availability, and the
    contact allowlist mode. The chat-surface recipes ride along so the
    panel can show what chat's /apps walk can add; direct apps come from
    /api/providers. No edit path — connecting happens in chat or the
    provider cards, where keys are pasted and consumed."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    config = request.app.state.config

    # which key names exist right now — names only, never values
    resolver = getattr(request.app.state, "resolver", None)
    known = await resolver.known_names() if resolver is not None else set()

    def _has_token(platform: str) -> bool:
        recipe = recipe_for(platform)
        if recipe is None or not recipe.env_names:
            return False
        return all(name in known for name in recipe.env_names)

    # live MCP state from the tool registry — a server that's up counts
    # its actions; one that hasn't answered yet reads "still connecting"
    tools = getattr(request.app.state, "tools", None)
    status = tools.mcp_status() if tools is not None else {}

    def _actions(server_name: str) -> int:
        return tools.server_action_count(server_name) if tools is not None else 0

    return {
        "connectors": [
            {
                "name": "telegram",
                "enabled": config.messaging.telegram.enabled,
                "has_token": _has_token("telegram"),
            }
        ],
        "mcp_servers": [
            {
                "name": s.name,
                "transport": s.transport.type,
                "enabled": s.enabled,
                "connected": bool(status.get(s.name)),
                "actions": _actions(s.name),
            }
            for s in config.mcp_servers
            if not is_legacy_composio_server(s.name)
        ],
        "screen_vision_available": getattr(request.app.state, "screen_vision", None) is not None,
        "contacts_mode": config.contacts.mode,
        "catalog": [
            {"key": r.key, "name": r.name, "blurb": r.blurb, "kind": r.kind} for r in CATALOG
        ],
    }


@router.get("/api/audit")
async def audit_feed(
    request: Request,
    response: Response,
    limit: int = 100,
    offset: int = 0,
    token: str | None = None,
) -> Any:
    """Recent audit entries plus the live chain verification — the panel
    shows both, so tampering is visible in the same view as the history.
    The full chain walk happens only when this explicit read asks for it."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    audit = request.app.state.audit
    page = _page_limit(limit, default=100)
    rows = await audit.recent(limit=page, offset=offset)
    chain = await audit.verify_chain()
    head = await audit.recent(limit=1) if offset else rows
    head_seq = max((r["seq"] for r in rows), default=0)
    etag = (
        f'W/"audit-{head_seq}-{len(rows)}-{offset}-{int(chain.ok)}-'
        f'{chain.entries}-{chain.first_bad_seq or 0}"'
    )
    if (not_modified := _conditional(request, etag)) is not None:
        return not_modified
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return {
        "entries": [
            {
                "seq": r["seq"],
                "actor": r["actor"],
                "tool": r["tool_name"],
                "decision": r["decision"],
                "rules_matched": r["rules_matched"],
                "outcome": r["outcome"],
                "hash": r["entry_hash"],
                "at": r["created_at"].isoformat(),
            }
            for r in rows
        ],
        "chain": {
            "ok": chain.ok,
            "entries": chain.entries,
            "first_bad_seq": chain.first_bad_seq,
            "problem": chain.problem,
            "head_hash": head[0]["entry_hash"] if head else None,
        },
    }


def _trace_label(trace):
    if trace.kind != "carry_out":
        return trace.label
    prefix, sep, tool = trace.label.partition(" — ")
    if sep and prefix.startswith("approval #") and prefix[10:].isdigit():
        return f"Approval #{prefix[10:]} — {describe_call(tool)}"
    return describe_call(trace.label)


@router.get("/api/traces")
async def traces_feed(
    request: Request,
    response: Response,
    limit: int = 30,
    offset: int = 0,
    token: str | None = None,
) -> Any:
    """Recent decision traces (the "why" to the audit's "what") for the
    web panel — summaries; the full payload comes per trace."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    traces = getattr(request.app.state, "traces", None)
    if traces is None:
        raise HTTPException(status_code=503, detail="decision traces not wired")
    page = _page_limit(limit, default=30)
    rows = await traces.recent_summaries(limit=page, offset=offset)
    etag = f'W/"traces-{max((t.id for t in rows), default=0)}-{len(rows)}-{offset}"'
    if (not_modified := _conditional(request, etag)) is not None:
        return not_modified
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return {
        "traces": [
            {
                "id": t.id,
                "kind": t.kind,
                "label": _trace_label(t),
                "at": t.created_at.isoformat(),
            }
            for t in rows  # recent() is newest first — the feed's order
        ]
    }


@router.get("/api/traces/{trace_id}")
async def trace_detail(trace_id: int, request: Request, token: str | None = None) -> dict:
    """One decision trace, decrypted for the owner's eyes: what triggered
    the act, the gate's ruling on every call, and what came back."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    traces = getattr(request.app.state, "traces", None)
    if traces is None:
        raise HTTPException(status_code=503, detail="decision traces not wired")
    trace = await traces.get(trace_id)
    if trace is None:
        raise HTTPException(status_code=404, detail=f"no trace {trace_id}")
    config = getattr(request.app.state, "config", None)
    return {
        "id": trace.id,
        "kind": trace.kind,
        "label": _trace_label(trace),
        "at": trace.created_at.isoformat(),
        # calls recorded before `plain` existed get the backend's sentence
        # at read time — old traces read exactly like new ones
        "payload": panel_payload(trace.payload, config.agent.locale if config else "en"),
    }


@router.get("/api/memory")
async def memory_feed(
    request: Request, limit: int = 50, offset: int = 0, token: str | None = None
) -> dict:
    """Everyone Aether has resolved a cross-platform identity for, with
    their linked handles and most recent relationship note."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    entities = getattr(request.app.state, "entities", None)
    if entities is None:
        raise HTTPException(status_code=503, detail="entity store is not wired")
    page = _page_limit(limit)
    people = await entities.list_people(limit=page, offset=offset)
    out = []
    for person in people:
        notes = await entities.notes_for(person.id, limit=1)
        out.append(
            {
                "id": person.id,
                "display_name": person.display_name,
                "confidence": person.confidence,
                "handles": [{"platform": p, "handle": h} for p, h in person.handles],
                "latest_note": (
                    {"at": notes[0].created_at.isoformat(), "payload": notes[0].payload}
                    if notes
                    else None
                ),
            }
        )
    return {"people": out}


def _memory_control(request: Request):
    control = getattr(request.app.state, "memory_control", None)
    if control is None:
        raise HTTPException(status_code=503, detail="memory control is not wired")
    return control


async def _invalidate_memory(request, *, disconnect=False):
    control = getattr(request.app.state, "memory_control", None)
    if control and hasattr(control, "access"):
        if disconnect:
            await control.access.pause_sources()
        else:
            await control.access.invalidate()


class MemoryUpdate(BaseModel):
    revision: int = Field(ge=0, strict=True)
    preferences: MemoryPreferences


async def _work(request, *, key=None, change=None, **options):
    headers = {"Cache-Control": "no-store"}
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to manage work.", headers=headers)
    try:
        store = request.app.state.work
        if change and change.kind and change.action in ("link", "add_output", "revise_output"):
            options = await work_choices(request, outputs=change.action != "link")
            if not any(
                o["kind"] == change.kind and o["id"] == change.reference for o in options["choices"]
            ):
                raise LookupError
        if change:
            result = await store.change(key, change)
            if change.action == "preview_handoff" and not await store.access.current(
                change.access_revision
            ):
                raise AccessChanged
            if change.action in ("preview_output", "download_output"):
                if not await store.access.current(change.access_revision):
                    raise AccessChanged
                headers.update(
                    {
                        "X-Content-Type-Options": "nosniff",
                        "Content-Security-Policy": "sandbox; default-src 'none'",
                    }
                )
                if change.action == "preview_output":
                    headers["X-Output-Review"] = result["review"]
                else:
                    headers["Content-Disposition"] = 'attachment; filename="output"'
                return Response(result["data"], media_type=result["mime"], headers=headers)
            return result
        return await store.inspect(key=key, **options)
    except AccessChanged:
        raise HTTPException(
            409, "Work or access changed. Refresh and review before trying again.", headers=headers
        ) from None
    except LookupError:
        raise HTTPException(404, "That work is no longer available.", headers=headers) from None
    except OutputUnavailable as exc:
        raise HTTPException(409, str(exc), headers=headers) from None
    except ValueError:
        raise HTTPException(
            400, "Check the details and confirm any outstanding decision.", headers=headers
        ) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            503, "Could not verify saved work. Refresh before retrying.", headers=headers
        ) from None


@router.get("/api/work")
async def list_work(request: Request, cursor: UUID | None = None):
    return await _work(request, cursor=cursor)


@router.get("/api/work/topics")
async def review_topics(request: Request):
    from fastapi.responses import JSONResponse

    from ..memory.topic_review import preview

    headers = {"Cache-Control": "no-store"}
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to review discussions.", headers=headers)
    try:
        return JSONResponse(await preview(request.app.state.work), headers=headers)
    except AccessChanged:
        raise HTTPException(
            409,
            "Check your memory permissions and refresh before reviewing discussions.",
            headers=headers,
        ) from None


@router.get("/api/work/choices")
async def work_choices(request: Request, outputs: bool = False):
    # Resolve labels on demand from the same owner views. Never pin a file
    # or save a copy of a source's contents on the objective.
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to manage work.")
    state = request.app.state
    store = state.work
    rev, prefs = await store.access.read()
    if not store.enabled or not rev or not prefs.allows("local"):
        raise HTTPException(409, "Work is paused.")
    options = []
    if not outputs:
        for row in await state.views.commitments_view(limit=30):
            options.append(
                {"kind": "commitment", "id": row.id, "plain": "Promise: " + row.text[:140]}
            )
    for row in await state.proactive_store.list(limit=30):
        if outputs and (row.memory_revision != rev or row.media_id is not None):
            continue
        options.append({"kind": "job", "id": row.id, "plain": "Background job: " + row.label})
    if not outputs:
        for row in await state.approvals.list_pending(limit=30):
            options.append(
                {
                    "kind": "approval",
                    "id": row.id,
                    "plain": "Approval: " + describe_call(row.tool_name, row.params),
                }
            )
    for row in await state.media_store.recent(limit=30):
        if outputs and (row.origin not in ("edit", "generated") or row.size > 16 * 1024**2):
            continue
        options.append(
            {
                "kind": "artifact",
                "id": row.media_id,
                "plain": "File: " + (row.filename or "Untitled"),
            }
        )
    if not await store.access.current(rev):
        raise HTTPException(409, "Refresh and review the current work.")
    return {"choices": options}


async def _attention(request, change=None):
    headers = {"Cache-Control": "no-store"}
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to review work.", headers=headers)
    try:
        return await request.app.state.attention.review(change)
    except AccessChanged:
        raise HTTPException(
            409, "Refresh and check the latest review queue.", headers=headers
        ) from None
    except Exception:
        raise HTTPException(503, "Could not verify the review queue.", headers=headers) from None


@router.get("/api/work/review")
async def review_queue(request: Request):
    return await _attention(request)


@router.post("/api/work/review")
async def review_change(request: Request, body: ReviewChange):
    return await _attention(request, body)


@router.get("/api/work/{key}")
async def inspect_work(request: Request, key: UUID):
    return await _work(request, key=key)


@router.post("/api/work/{key}")
async def change_work(request: Request, key: UUID, body: WorkChange):
    return await _work(request, key=key, change=body)


class ProfileRevision(BaseModel, extra="forbid", strict=True):
    expected: int = Field(ge=0)
    version: str = Field(min_length=1, max_length=128)
    position: int | None = Field(default=None, ge=0)
    text: str = Field(max_length=500)
    claim: int | None = Field(default=None, gt=0)


@router.get("/api/memory/profile")
async def memory_profile(request: Request):
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to review your profile.")
    workspace = getattr(request.app.state, "workspace", None)
    if not workspace:
        return None
    expected, _ = await _memory_control(request).access.read()
    return {"expected": expected, **await workspace.knowledge()}


@router.put("/api/memory/profile")
async def revise_profile(request: Request, body: ProfileRevision):
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to change your profile.")
    workspace = getattr(request.app.state, "workspace", None)
    if not workspace:
        raise HTTPException(503, "Your workspace is unavailable.")
    try:
        await _memory_control(request).revise_profile(workspace, **body.model_dump())
    except AccessChanged as exc:
        raise HTTPException(409, "Memory changed. Refresh before editing again.") from exc
    except ValueError as exc:
        raise HTTPException(
            422, "Review the entry. Use a single line without credentials or duplicate settings."
        ) from exc
    except Exception as exc:
        raise HTTPException(
            503, "Could not verify your profile. Refresh before editing again."
        ) from exc
    return await memory_profile(request)


@router.get("/api/memory/controls")
async def memory_controls(request: Request):
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to review memory.")
    try:
        revision, preferences = await _memory_control(request).access.read()
    except Exception as exc:
        raise HTTPException(
            503, "Memory preferences are unavailable. Nothing was enabled."
        ) from exc
    return {
        "revision": revision,
        "preferences": preferences.model_dump(),
        "ceiling": request.app.state.config.continuity_ceiling,
    }


@router.put("/api/memory/controls")
async def update_memory_controls(request: Request, body: MemoryUpdate):
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to change memory.")
    try:
        access = _memory_control(request).access
        rev, previous = await access.read()
        if rev != body.revision or not previous.accepts(
            body.preferences, request.app.state.config.continuity_ceiling
        ):
            raise AccessChanged
        async with access.change(body.preferences, expected=rev):
            pass
    except AccessChanged as exc:
        raise HTTPException(409, "Memory changed. Refresh and review your choices.") from exc
    except Exception as exc:
        raise HTTPException(
            503, "Could not confirm the change. Refresh before continuing."
        ) from exc
    return await memory_controls(request)


@router.post("/api/memory/preview")
async def memory_preview(request: Request, body: MemoryForgetBody):
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to review memory.")
    return {"plain": await _memory_control(request).preview(body.kind, body.id)}


@router.get("/api/memory/overview")
async def memory_overview(request: Request, token: str | None = None) -> dict:
    """What memory holds right now, and which parts are on — one status read."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    return await _memory_control(request).overview()


@router.get("/api/memory/items")
async def memory_items(
    request: Request, q: str = "", limit: int = 30, token: str | None = None
) -> dict:
    """The remembered items, newest first — or what a search finds.

    Each row is one plain sentence the backend authored; `kind` and `source`
    are for the panel's own vocabulary, never shown raw.
    """
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    items = await _memory_control(request).items(query=q, limit=min(limit, 100))
    return {"items": items}


@router.get("/api/memory/claims")
async def memory_claims(request: Request, limit: int = 50, token: str | None = None) -> dict:
    """The active claims, open promises and saved summaries, each forgettable."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    claims = await _memory_control(request).claims(limit=min(limit, 100))
    return {"claims": claims}


@router.post("/api/memory/commitments/{commitment_id}/keep/{update_id}")
async def keep_commitment(request: Request, commitment_id: int, update_id: int) -> dict:
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to manage promises.")
    if not all(0 < value < 2**63 for value in (commitment_id, update_id)):
        raise HTTPException(400, "Choose an open promise and its update.")
    if not await _memory_control(request).keep_commitment(commitment_id, update_id):
        raise HTTPException(409, "That update is no longer current. Refresh to review the promise.")
    return {"kept": True}


@router.post("/api/memory/commitments/{commitment_id}/complete")
async def complete_commitment(request: Request, commitment_id: int) -> dict:
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to manage promises.")
    if not 0 < commitment_id < 2**63:
        raise HTTPException(400, "Choose an open promise.")
    control = _memory_control(request)
    if not await control.complete_commitment(commitment_id):
        raise HTTPException(409, "This promise is no longer open. Refresh to see the latest list.")
    return {"completed": True, "overview": await control.overview()}


@router.post("/api/memory/forget")
async def memory_forget(body: MemoryForgetBody, request: Request, token: str | None = None) -> dict:
    """Forget one item for good. Audited; the tombstone keeps it gone."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    control = _memory_control(request)
    forget = {
        "event": control.forget_event,
        "fact": control.forget_fact,
        "commitment": control.forget_commitment,
        "summary": control.forget_summary,
        "evidence": getattr(control, "forget_evidence", None),
    }.get((body.kind or "").strip().lower())
    if forget is None:
        raise HTTPException(
            status_code=400, detail="kind must be event, fact, commitment, summary or evidence"
        )
    if body.id < 1:
        raise HTTPException(status_code=400, detail="id must be a stored item's id")
    report = await forget(body.id)
    if not report.found:
        raise HTTPException(status_code=404, detail="nothing stored under that id")
    return {
        "forgot": True,
        "note": report.note,
        "overview": await control.overview(),
    }


@router.get("/api/tasks/priorities")
async def task_priorities(request: Request, response: Response):
    """An on-demand owner-wide view. Do not republish chat-local material."""
    headers = {"Cache-Control": "no-store"}
    response.headers.update(headers)
    if not _authorized(request, None):
        raise HTTPException(401, "Sign in to review priorities.", headers=headers)
    try:
        access = _memory_control(request).access
        revision, prefs = await access.read()
        if prefs.restricted:
            return {"paused": True, "items": []}
        now = datetime.now(UTC)
        with use_scope(None):
            rows = await request.app.state.views.priorities(now=now, require_source=True)
        if not await access.current(revision):
            raise AccessChanged
    except AccessChanged as exc:
        raise HTTPException(
            409, "Memory changed. Refresh your priorities.", headers=headers
        ) from exc
    except Exception as exc:
        raise HTTPException(503, "Could not check your priorities.", headers=headers) from exc
    return {
        "paused": False,
        "items": [
            {
                "id": row.id,
                "plain": row.text[:240],
                "waiting": row.kind == "awaiting_reply",
                "overdue": bool(row.due_at and row.due_at < now),
                "due": row.due_at,
            }
            for row in rows
        ],
    }


@router.get("/api/tasks")
async def tasks_feed(
    request: Request, limit: int = 50, offset: int = 0, token: str | None = None
) -> dict:
    """Scheduled actions — persisted, survive restarts, run through the
    same authorization gate as everything else when they fire."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=503, detail="scheduler is not wired")
    page = _page_limit(limit)
    actions = await scheduler.list(limit=page, offset=offset)
    return {
        "tasks": [
            {
                "id": a.id,
                "label": a.label,
                "run_at": a.run_at.isoformat(),
                "status": a.status,
                "payload": a.payload,
                "created_at": a.created_at.isoformat(),
            }
            for a in actions
        ]
    }


@router.get("/api/alerts")
async def alerts_feed(
    request: Request, limit: int = 50, offset: int = 0, token: str | None = None
) -> dict:
    """Alerts and reminders, newest first, with the plain condition and
    time the backend already authored. The status word is vocabulary, not
    free text; nothing internal is rendered here."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    engine = getattr(request.app.state, "alerts", None)
    store = getattr(request.app.state, "alerts_store", None)
    if engine is None or store is None:
        raise HTTPException(status_code=503, detail="alerts are not wired")
    page = _page_limit(limit)
    rows = await store.list(limit=page, offset=offset)
    scheduler = getattr(request.app.state, "scheduler", None)
    jobs = await scheduler.list(limit=page, offset=offset) if scheduler else []
    return {
        "next_offset": offset + page if len(rows) == page or len(jobs) == page else None,
        "alerts": [
            {
                "id": row.id,
                "ref": row.ref,
                "action_review": bool(row.spec.action and not row.spec.target_revision),
                "title": row.spec.title,
                "kind": row.spec.kind,
                "condition": engine.describe(row.spec),
                "when": engine.when(row.spec) if row.spec.is_reminder else "",
                "style": row.spec.style,
                "status": row.status,
                "last_notified_at": (
                    row.last_notified_at.isoformat() if row.last_notified_at else ""
                ),
                "created_at": row.created_at.isoformat(),
            }
            for row in rows
        ]
        + [
            {
                "id": job.id,
                "ref": job.ref,
                "kind": "job",
                "title": job.label,
                "status": job.status,
                "when": job.run_at.isoformat(),
            }
            for job in jobs
        ],
    }


class CancelBody(BaseModel):
    ref: str


@router.post("/api/alerts/cancel")
async def cancel_time_work(body: CancelBody, request: Request, token: str | None = None) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    engine = getattr(request.app.state, "alerts", None)
    if engine is None:
        raise HTTPException(status_code=503, detail="Alerts unavailable.")
    result = await engine.cancel(body.ref, panel_action())
    if result.is_error:
        raise HTTPException(status_code=409, detail=result.message)
    return {"message": result.message, **result.receipt}


class AlertToggleBody(BaseModel):
    enabled: bool = Field(strict=True)
    ref: str


@router.patch("/api/alerts/{alert_id}")
async def update_alert_feed(
    alert_id: int, body: AlertToggleBody, request: Request, token: str | None = None
) -> dict:
    """Pause or resume one alert from the panel. The click is the owner's
    own act, so it carries the same provenance a chat message does."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    engine = getattr(request.app.state, "alerts", None)
    if engine is None:
        raise HTTPException(status_code=503, detail="alerts are not wired")
    selected = await engine.resolve(body.ref)
    if not selected or selected.id != alert_id:
        raise HTTPException(status_code=409, detail="This item changed. Select it again.")
    outcome = await engine.set_enabled(
        alert_id, body.enabled, panel_action(), revision=selected.revision
    )
    return {"message": outcome.message}


@router.delete("/api/alerts/{alert_id}")
async def delete_alert_feed(
    alert_id: int, request: Request, ref: str, token: str | None = None
) -> dict:
    """Remove one alert from the panel."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    engine = getattr(request.app.state, "alerts", None)
    if engine is None:
        raise HTTPException(status_code=503, detail="alerts are not wired")
    selected = await engine.resolve(ref)
    if not selected or selected.id != alert_id:
        raise HTTPException(status_code=409, detail="This item changed. Select it again.")
    outcome = await engine.remove(alert_id, panel_action(), revision=selected.revision)
    return {"message": outcome.message}


_WORKSPACE_FILES = ("identity", "soul", "agents", "user", "memory")


# the verdict buttons a finished row offers — the same options the chat
# surfaces got, decided in one place so the panel can't drift from them
def _verdict_options(task) -> list[str]:
    if task.skill == "preparation" and (not task.result or (task.plan or {}).get("deleted")):
        return []
    if task.status == "waiting" and not (task.plan or {}).get("approval_id"):
        return []
    if task.status not in (DONE, "waiting") or task.feedback is not None:
        return []  # no verdict applies to work that never finished or moved on
    return (
        ["approve", "revise", "discard"]
        if (task.plan or {}).get("approval_id") is not None
        else ["approve", "discard"]
    )


def _task_status(task):
    # Never return the private review, including results saved by earlier versions.
    if task.skill != "preparation":
        return task.result
    if task.status == "failed":
        return "The check could not finish. Check your connections and directions."
    if task.status != DONE or not task.result:
        return None
    plan = task.plan or {}
    if plan.get("deleted"):
        return "Private draft deleted."
    if plan.get("decision_pending") and not task.feedback:
        return "A decision is waiting for private delivery. You can ask for the draft in a connected chat."
    if plan.get("kept_private"):
        return "Prepared quietly. Ask for your saved work in a connected private chat."
    targets = set(plan.get("chats", []))
    delivered = targets.intersection(plan.get("delivered", []))
    if delivered and delivered == targets:
        return "Prepared work delivered to all connected private chats."
    if delivered:
        return f"Delivery confirmed in {len(delivered)} of {len(targets)} private chats. Ask for the draft in a connected chat."
    return "Delivery not confirmed. Ask for your saved draft in a connected private chat."


@router.get("/api/proactive/tasks")
async def proactive_tasks_feed(
    request: Request, limit: int = 50, offset: int = 0, token: str | None = None
) -> dict:
    """The background worker's task rows — the same list a chat-surface
    result notification summarizes, newest first. A row's `options` are
    the one-tap verdicts that still apply to it."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    store = getattr(request.app.state, "proactive_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="proactive worker is not wired")
    page = _page_limit(limit)
    tasks = await store.list(limit=page, offset=offset)
    return {
        "tasks": [
            {
                "id": t.id,
                "skill": t.skill,
                "label": t.label,
                "status": t.status,
                "result": _task_status(t),
                "feedback": t.feedback,
                "feedback_note": t.feedback_note,
                "provider": t.provider,
                "day": t.day,
                "created_at": t.created_at.isoformat(),
                "options": _verdict_options(t),
                "actions": _actions(request, "task", t, _verdict_options(t)),
            }
            for t in tasks
        ]
    }


@router.post("/api/proactive/tasks/{task_id}/decide")
async def decide_proactive_task(
    task_id: int, body: TaskVerdictBody, request: Request, token: str | None = None
) -> dict:
    """The panel's one-tap verdicts on a finished task's result — the same
    path a chat-surface button takes. `note` is the plain-words
    acknowledgment (or why the tap didn't apply); None means the
    carried-out action's own words are the acknowledgment."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    worker = getattr(request.app.state, "proactive_worker", None)
    if worker is None:
        raise HTTPException(status_code=503, detail="proactive worker is not wired")
    if body.verdict not in ("approve", "revise", "discard"):
        raise HTTPException(status_code=400, detail="unknown verdict")
    task = await request.app.state.proactive_store.get(task_id)
    _check_action(
        _actions(request, "task", task, _verdict_options(task)) if task else {},
        body.verdict,
        body.reference,
    )
    note = await worker.decide_task(task_id, body.verdict)
    return {"ok": True, "note": note}


@router.get("/api/profile")
async def profile_feed(request: Request, token: str | None = None) -> dict:
    """Who the user is, as they have signed off on it: the confirmed
    profile plus the pending entries waiting for one yes — the same
    batch the chat confirmation message lists."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    workspace = getattr(request.app.state, "workspace", None)
    if workspace is None:
        raise HTTPException(status_code=503, detail="workspace is not enabled")
    return {
        "confirmed": [_entry_dict(e) for e in await workspace.profile()],
        "pending": [_entry_dict(e) for e in await workspace.pending_profile()],
    }


@router.post("/api/profile/confirm")
async def confirm_profile_entries(
    body: ProfileConfirmBody, request: Request, token: str | None = None
) -> dict:
    """The panel's "yes" on pending profile entries — the same flip the
    chat confirmation makes. Entries that aren't pending are left
    alone, so a stale tap confirms nothing."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    workspace = getattr(request.app.state, "workspace", None)
    if workspace is None:
        raise HTTPException(status_code=503, detail="workspace is not enabled")
    await _invalidate_memory(request)
    confirmed = await workspace.confirm_profile(body.ids)
    return {"ok": True, "confirmed": confirmed}


def _entry_dict(entry: WorkspaceEntry) -> dict:
    return {
        "id": entry.id,
        "text": entry.text,
        "source": entry.source,  # "agent" | "user" | "human" (typed straight into the file)
        "at": entry.at,
        "status": entry.status,
        "confidence": entry.confidence,
    }


@router.get("/api/workspace")
async def workspace_feed(request: Request, token: str | None = None) -> dict:
    """Read-only view of the human-editable workspace: each curated file's
    parsed entries, so the panel can show generated vs human-authored
    content distinctly, plus whether first-run setup is still pending."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    workspace = getattr(request.app.state, "workspace", None)
    if workspace is None:
        raise HTTPException(status_code=503, detail="workspace is not enabled")
    needs_bootstrap, raw = await workspace.feed()
    return {
        "needs_bootstrap": needs_bootstrap,
        "files": {
            key: {
                "raw": text,
                "entries": [_entry_dict(e) for e in parse_entries(text)],
            }
            for key, text in raw.items()
        },
    }


@router.put("/api/workspace/{file}")
async def workspace_write(
    file: str, body: WorkspaceTextBody, request: Request, token: str | None = None
) -> dict:
    """Save a direct edit to one of the curated workspace files — the
    control center's save path for human-authored content. Goes through
    the same secret guard as the agent's own writes."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    workspace = getattr(request.app.state, "workspace", None)
    if workspace is None:
        raise HTTPException(status_code=503, detail="workspace is not enabled")
    try:
        await _invalidate_memory(request)
        await workspace.write_raw(file, body.text)
    except SecretRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WorkspaceWriteError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/api/workspace/daily")
async def workspace_daily_feed(
    request: Request, date: str | None = None, token: str | None = None
) -> dict:
    """One day's working notes — defaults to today."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    workspace = getattr(request.app.state, "workspace", None)
    if workspace is None:
        raise HTTPException(status_code=503, detail="workspace is not enabled")
    resolved = date or workspace.today()
    try:
        entries = await workspace.entries("daily", date_str=resolved)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": resolved, "entries": [_entry_dict(e) for e in entries]}


@router.get("/api/workspace/search")
async def workspace_search_feed(
    request: Request, query: str = "", limit: int = 10, token: str | None = None
) -> dict:
    """Deterministic keyword search across the whole workspace — identity,
    soul, agent instructions, user preferences, long-term memory, and
    recent daily notes."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    workspace = getattr(request.app.state, "workspace", None)
    if workspace is None:
        raise HTTPException(status_code=503, detail="workspace is not enabled")
    hits = await workspace.search(query, limit=min(limit, 50))
    return {"hits": [{"file": h.file, "id": h.id, "text": h.text, "score": h.score} for h in hits]}


# -- workspace import/export --------------------------------------------------------


@router.post("/api/workspace/export")
async def workspace_export(
    body: WorkspaceExportBody, request: Request, token: str | None = None
) -> Response:
    """Seal the workspace under a passphrase and stream it back. The
    plaintext exists only in this process; the response is already sealed."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    workspace = getattr(request.app.state, "workspace", None)
    if workspace is None:
        raise HTTPException(status_code=503, detail="workspace is not enabled")
    try:
        # scrypt is CPU-bound and memory-hard; keep it off the event loop so
        # an export does not stall the agent tick, chat, or other requests
        bundle = await asyncio.to_thread(
            export_bundle, await workspace.export_files(), body.passphrase
        )
    except CryptoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=bundle,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="aether-workspace.aeth"'},
    )


@router.post("/api/workspace/import")
async def workspace_import(
    body: WorkspaceImportBody, request: Request, token: str | None = None
) -> dict:
    """Open a passphrase-protected export and write its files back. A wrong
    passphrase and a corrupt file read the same: one plain refusal."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    workspace = getattr(request.app.state, "workspace", None)
    if workspace is None:
        raise HTTPException(status_code=503, detail="workspace is not enabled")
    try:
        files = await asyncio.to_thread(_open_bundle, body.bundle, body.passphrase)
        # the owner restoring their own passphrase-protected bundle: the
        # secret scan guards agent writes, not a restore
        await _invalidate_memory(request)
        written = await workspace.import_files(files, trusted=True)
    except (CryptoError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "files": written}


def _open_bundle(bundle_b64: str, passphrase: str) -> dict[str, str]:
    return import_bundle(base64.b64decode(bundle_b64, validate=True), passphrase)


# -- one-time workbench transfers -------------------------------------------------
# The token in the path IS the authentication: random 32 bytes, single-use,
# dead within minutes. No API token is ever sent, and the routes answer to
# nothing else.

_RESULT_TEXT_LIMIT = 1024 * 1024  # a generous log — anything past is clipped


def _clip_result_text(text: str) -> str:
    return text if len(text) <= _RESULT_TEXT_LIMIT else text[:_RESULT_TEXT_LIMIT] + "…"


class WorkbenchResultBody(BaseModel):
    exit_code: int
    stdout: str = ""
    stderr: str = ""


@router.get("/api/workbench/{kind}/{token}")
async def workbench_transfer_get(kind: str, token: str, request: Request) -> dict:
    """A batch runner pulls its job's files here — once. Unknown, spent, or
    expired URLs are simply not found."""
    if kind != "bundle":
        raise HTTPException(status_code=404, detail="no such transfer")
    transfers = getattr(request.app.state, "transfers", None)
    if transfers is None:
        raise HTTPException(status_code=503, detail="workbench transfers not wired")
    payload = await transfers.take_bundle(token)
    if payload is None:
        raise HTTPException(status_code=404, detail="no such transfer")
    return payload


@router.post("/api/workbench/{kind}/{token}")
async def workbench_transfer_post(
    kind: str, token: str, body: WorkbenchResultBody, request: Request
) -> dict:
    """A batch runner pushes its job's outcome here — once. The streams are
    clipped server-side before they are stored."""
    if kind != "result":
        raise HTTPException(status_code=404, detail="no such transfer")
    transfers = getattr(request.app.state, "transfers", None)
    if transfers is None:
        raise HTTPException(status_code=503, detail="workbench transfers not wired")
    stored = await transfers.post_result(
        token,
        {
            "exit_code": body.exit_code,
            "stdout": _clip_result_text(body.stdout),
            "stderr": _clip_result_text(body.stderr),
        },
    )
    if not stored:
        raise HTTPException(status_code=404, detail="no such transfer")
    return {"stored": True}


# -- direct provider connections ------------------------------------------------
# The panel and the chat walk both start here. OAuth returns to the callback
# with a single-use state; the callback is the only route in this file that
# is not token-guarded, because the browser is the caller and the state is
# the authentication.


class ProviderTokenBody(BaseModel):
    token: str
    expires_at: str | None = None


class ProviderClientBody(BaseModel):
    client_id: str
    client_secret: str


class ProviderPickerBody(BaseModel):
    api_key: str
    app_id: str


class ProviderPickedFile(BaseModel):
    id: str = ""
    name: str = ""
    mime_type: str = ""


class ProviderPickedBody(BaseModel):
    files: list[ProviderPickedFile] = Field(default_factory=list)


def _provider_runtime(request: Request):
    runtime = getattr(request.app.state, "provider_runtime", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="provider connections are not wired")
    return runtime


@router.get("/api/providers")
async def providers_feed(request: Request, token: str | None = None) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    return await _provider_runtime(request).feed()


@router.get("/api/providers/{provider}/setup")
async def provider_setup(provider: str, request: Request, token: str | None = None) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    try:
        return await _provider_runtime(request).setup_recipe(provider)
    except ProviderError as exc:
        raise HTTPException(status_code=404, detail=exc.plain) from exc


@router.put("/api/providers/{provider}/client")
async def provider_client(
    provider: str,
    body: ProviderClientBody,
    request: Request,
    token: str | None = None,
) -> dict:
    """Write-only client setup. The values are encrypted in the secret
    store; this response only says whether the provider is configured."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    try:
        return await _provider_runtime(request).save_client(
            provider, body.client_id, body.client_secret
        )
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=exc.plain) from exc


@router.get("/api/providers/{provider}/picker")
async def provider_picker(provider: str, request: Request, token: str | None = None) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    try:
        return await _provider_runtime(request).picker_recipe(provider)
    except ProviderError as exc:
        raise HTTPException(status_code=404, detail=exc.plain) from exc


@router.put("/api/providers/{provider}/picker")
async def provider_picker_setup(
    provider: str,
    body: ProviderPickerBody,
    request: Request,
    token: str | None = None,
) -> dict:
    """Write-only picker setup. The values are public browser identifiers,
    but the reply never echoes them."""
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    try:
        return await _provider_runtime(request).save_picker(provider, body.api_key, body.app_id)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=exc.plain) from exc


@router.post("/api/providers/{app}/picked")
async def provider_picked(
    app: str,
    body: ProviderPickedBody,
    request: Request,
    token: str | None = None,
) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    try:
        return await _provider_runtime(request).record_picker_selection(
            app, [file.model_dump() for file in body.files]
        )
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=exc.plain) from exc


@router.post("/api/providers/{app}/connect")
async def provider_connect(
    app: str,
    request: Request,
    mode: str | None = None,
    token: str | None = None,
) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    try:
        result = await _provider_runtime(request).connect(app, auth_mode=mode)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=exc.plain) from exc
    return result.__dict__


@router.post("/api/providers/{app}/token")
async def provider_connect_token(
    app: str, body: ProviderTokenBody, request: Request, token: str | None = None
) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    expires_at = None
    if body.expires_at:
        try:
            expires_at = datetime.fromisoformat(body.expires_at)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="that expiry isn't a date") from exc
    try:
        connection = await _provider_runtime(request).connect_token(
            app, body.token.strip(), expires_at=expires_at
        )
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=exc.plain) from exc
    agent = getattr(request.app.state, "agent", None)
    if agent is not None and connection.app:
        try:
            await agent.announce_provider_connection(connection.app, connection.account_label)
        except Exception:
            log.exception("provider token connection announcement failed")
    return {
        "connected": True,
        "app": app,
        "identity": connection.account_label,
    }


@router.post("/api/providers/{app}/disconnect")
async def provider_disconnect(app: str, request: Request, token: str | None = None) -> dict:
    if not _authorized(request, token):
        raise HTTPException(status_code=401, detail="bad or missing token")
    try:
        await _invalidate_memory(request, disconnect=True)
        await _provider_runtime(request).disconnect(app)
    except ProviderError as exc:
        raise HTTPException(status_code=400, detail=exc.plain) from exc
    return {"disconnected": True, "app": app}


@router.get("/api/oauth/{provider}/callback")
async def provider_oauth_callback(
    provider: str,
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
) -> Response:
    """The browser lands here after consent. The state row is single-use;
    success redirects to the panel, failure says so in plain words."""
    if error or not code or not state:
        return Response(
            "the sign-in didn't finish — nothing was connected. Open Apps and try again.",
            status_code=400,
            media_type="text/plain",
        )
    try:
        connection = await _provider_runtime(request).handle_callback(
            provider, code=code, state=state
        )
    except ProviderError as exc:
        return Response(
            f"the sign-in didn't finish — {exc.plain}. Open Apps and try again.",
            status_code=400,
            media_type="text/plain",
        )
    agent = getattr(request.app.state, "agent", None)
    if agent is not None and connection.app:
        try:
            await agent.announce_provider_connection(connection.app, connection.account_label)
        except Exception:
            log.exception("provider connection announcement failed")
    return RedirectResponse(url="/#/apps", status_code=303)
