"""Owner authentication, vault controls, and Cloudflare authorization setup."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from hashlib import sha256
from time import monotonic
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..providers.store import ProviderStore
from .errors import VaultProtocolError
from .pairing import device_origin, panel_origin, pins_of, verified_manifest
from .runtime import STORAGE_ERRORS, VaultRuntime
from .schedule_wake import accept_wake
from .schema import (
    MEDIA_TYPE,
    NONCE_BYTES,
    b64u_decode,
    b64u_encode,
    loads_strict,
    vault_path,
)
from .scope import VaultClosed
from .store import VaultStore

router = APIRouter()
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_MAX_ENVELOPE_BYTES = 128 * 1024
_PANEL_COOKIE = "__Host-aether-panel"
_PANEL_COOKIE_AGE = 400 * 24 * 60 * 60


def _panel_cookie(response: Response, token: str = "") -> None:
    response.set_cookie(
        _PANEL_COOKIE,
        token,
        max_age=_PANEL_COOKIE_AGE if token else 0,
        secure=True,
        httponly=True,
        samesite="strict",
    )


def _token_hash(token: str) -> bytes:
    try:
        return sha256(b64u_decode(token, field="token", length=NONCE_BYTES)).digest()
    except VaultProtocolError:
        raise VaultProtocolError("unauthorized") from None


def _error(error: VaultProtocolError) -> Response:
    return JSONResponse(error.payload(), status_code=error.status, headers=_HEADERS)


def bearer_hash(request: Request) -> bytes:
    if any(
        key.lower() in {"token", "access_token", "authorization"} for key in request.query_params
    ):
        raise VaultProtocolError("unauthorized")
    credentials = request.headers.getlist("authorization")
    if len(credentials) != 1:
        raise VaultProtocolError("unauthorized")
    scheme, _, token = credentials[0].partition(" ")
    if scheme.lower() != "bearer":
        raise VaultProtocolError("unauthorized")
    return _token_hash(token)


async def _device(request: Request):
    token_hash = bearer_hash(request)
    origins = request.headers.getlist("origin")
    if len(origins) > 1:
        raise VaultProtocolError("unauthorized")
    runtime: VaultRuntime | None = getattr(request.app.state, "vault_runtime", None)
    if runtime is None:
        raise VaultProtocolError("unavailable")
    return runtime, await runtime.device_service(token_hash, origins[0] if origins else None)


@router.get(vault_path("status"))
async def status(request: Request) -> Response:
    runtime: VaultRuntime = request.app.state.vault_runtime
    try:
        response_headers = {**_HEADERS, "X-Aether-Page-Resume": "1"}
        if request.headers.getlist("authorization"):
            token = bearer_hash(request)
            session = await runtime.store.active_session(token, "device")
            if session is None:
                session = await runtime.store.active_session(token, "panel")
            if session is None:
                # A bearer from before a lock keeps its meaning: the owner
                # locked the vault, so the panel shows the lock rather than an
                # ambiguous sign-out. A revoked installation says nothing.
                if await runtime.store.session_was_locked(token):
                    raise VaultProtocolError("locked")
                raise VaultProtocolError("unauthorized")
            body = {"state": session["state"], "epoch": session["epoch"]}
            response_headers["X-Aether-Vault-Access"] = await runtime.delegate.access_revision(
                session["vault_id"]
            )
        else:
            row = await runtime.store.installation()
            body = {"pairing_required": row is None}
            if row is None:
                # The enrollment QR asks the phone to verify the fetched
                # signer against the printed fingerprint; this is the only
                # pre-pair surface that can carry it.
                kid = getattr(runtime, "public_signer_kid", None)
                key = getattr(runtime, "public_signer_key", None)
                if kid and key:
                    body["server_kid"] = kid
                    body["server_public"] = b64u_encode(key)
        return JSONResponse(body, headers=response_headers)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post(vault_path("status"))
async def resume_panel(request: Request) -> Response:
    """Restore a browser bearer from a same-origin cookie with a live session."""
    token = request.cookies.get(_PANEL_COOKIE)
    if token is None:
        return Response(status_code=204, headers=_HEADERS)
    try:
        runtime = _runtime(request)
        row = await runtime.store.installation()
        pinned = pins_of(row).get("origin") if row is not None else None
        if pinned is None or request.headers.getlist("origin") != [pinned]:
            return _error(VaultProtocolError("unauthorized"))
        token_hash = _token_hash(token)
        session = await runtime.store.active_session(token_hash, "panel")
        if session is None:
            if await runtime.store.session_was_locked(token_hash):
                raise VaultProtocolError("locked")
            raise VaultProtocolError("unauthorized")
        if session["state"] != "available":
            raise VaultProtocolError("locked")
        response = JSONResponse(
            {"token": token, "state": session["state"], "epoch": session["epoch"]},
            headers={
                **_HEADERS,
                "X-Aether-Page-Resume": "1",
                "X-Aether-Vault-Access": await runtime.delegate.access_revision(
                    session["vault_id"]
                ),
            },
        )
        _panel_cookie(response, token)
        return response
    except VaultProtocolError as exc:
        response = _error(exc)
        if exc.code == "unauthorized":
            _panel_cookie(response)
        return response
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


async def wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


@router.get(vault_path("pending"))
@router.post(vault_path("grant"))
@router.post(vault_path("deny"))
@router.post(vault_path("lease_callbacks"))
@router.get("/api/v1/vault/migration-request")
@router.post("/api/v1/vault/migration-grant")
async def retired_issuance() -> Response:
    return JSONResponse({"code": "delegate_setup_required"}, status_code=410, headers=_HEADERS)


async def _json(request: Request) -> object:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != MEDIA_TYPE:
        raise VaultProtocolError("malformed")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _MAX_ENVELOPE_BYTES:
            raise VaultProtocolError("malformed")
        raw.extend(chunk)
    try:
        return loads_strict(raw.decode("utf-8"))
    except VaultProtocolError:
        raise
    except (ValueError, RecursionError):
        raise VaultProtocolError("malformed") from None


def _runtime(request: Request) -> VaultRuntime:
    runtime: VaultRuntime | None = getattr(request.app.state, "vault_runtime", None)
    if runtime is None:
        raise VaultProtocolError("unavailable")
    return runtime


async def _post(request: Request, action: Callable[[VaultRuntime, object], Awaitable[object]]):
    try:
        body = await _json(request)
        result = await action(_runtime(request), body)
        if result is None:
            return Response(status_code=204, headers=_HEADERS)
        return JSONResponse(result, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except RecursionError:
        return _error(VaultProtocolError("malformed"))
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post(vault_path("pair"))
async def pair(request: Request) -> Response:
    return await _post(request, lambda runtime, body: runtime.pairing.pair(body))


@router.post(vault_path("challenge"))
async def challenge(request: Request) -> Response:
    return await _post(
        request,
        lambda runtime, body: runtime.pairing.challenge(
            body,
            server_public=b64u_encode(runtime.public_signer_key)
            if runtime.public_signer_key
            else None,
            origins=request.headers.getlist("origin"),
        ),
    )


@router.post(vault_path("restore"))
async def restore(request: Request) -> Response:
    return await _post(
        request, lambda runtime, body: runtime.restore(body, request.headers.getlist("origin"))
    )


@router.get(vault_path("manifest"))
async def manifest(request: Request) -> Response:
    try:
        runtime = _runtime(request)
        session = await runtime.store.device_session(bearer_hash(request))
        row = await runtime.store.installation()
        if (
            session is None
            or row is None
            or any(
                session[field] != row[field]
                for field in ("vault_id", "device_id", "epoch", "generation")
            )
        ):
            raise VaultProtocolError("unauthorized")
        device_origin(request.headers.getlist("origin"), pins_of(row).get("origin"))
        verified_manifest(row)
        return JSONResponse(loads_strict(row["manifest"]), headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post(vault_path("recovery_authority"))
async def recovery_authority(request: Request) -> Response:
    return await _post(
        request,
        lambda runtime, body: runtime.rotation.replace_recovery_authority(
            body, bearer_hash(request), request.headers.getlist("origin")
        ),
    )


@router.post(vault_path("rotation"))
async def rotation() -> Response:
    return JSONResponse({"code": "delegate_setup_required"}, status_code=410, headers=_HEADERS)


@router.post("/api/v1/vault/delegate/rotation")
async def delegate_rotation(request: Request) -> Response:
    async def apply(runtime, body):
        try:
            return await runtime.rotation.request(
                body, bearer_hash(request), request.headers.getlist("origin")
            )
        except VaultClosed as exc:
            raise VaultProtocolError("expired_request") from exc

    return await _post(request, apply)


async def _delegate_owner(request: Request):
    runtime = _runtime(request)
    token = bearer_hash(request)
    session = await runtime.store.active_session(token, "panel")
    installation = await runtime.store.installation()
    if installation is None:
        raise VaultProtocolError("unauthorized")
    origin = pins_of(installation).get("origin")
    if session is None:
        session = await runtime.store.device_session(token)
        device_origin(request.headers.getlist("origin"), origin)
    elif request.method != "GET" or request.headers.getlist("origin"):
        panel_origin(request.headers.getlist("origin"), origin)
    if session is None or session["vault_id"] != installation["vault_id"]:
        raise VaultProtocolError("unauthorized")
    return runtime, session["vault_id"]


@router.get("/api/v1/vault/delegate/setup")
async def delegate_setup(request: Request) -> Response:
    try:
        runtime, service = await _device(request)
        item = service.installation
        current = await runtime.delegate.get(item.vault_id)
        return JSONResponse(
            runtime.delegate.setup()
            | {"sequence": 1 if current is None else current["sequence"] + 1},
            headers=_HEADERS,
        )
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post("/api/v1/vault/delegate/prepare")
async def delegate_prepare(request: Request) -> Response:
    try:
        runtime, service = await _device(request)
        body = await _json(request)
        if not isinstance(body, dict) or set(body) != {"authorization", "revoke_digest"}:
            raise VaultProtocolError("bad_field")
        revoke = b64u_decode(body["revoke_digest"], field="revoke_digest", length=32)
        sequence = await runtime.prepare_delegate(service, body["authorization"], revoke)
        return JSONResponse({"sequence": sequence}, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post("/api/v1/vault/delegate/confirm")
async def delegate_confirm(request: Request) -> Response:
    try:
        runtime, service = await _device(request)
        return JSONResponse(await runtime.confirm_delegate(service), headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.get("/api/v1/vault/delegate/permit")
async def credential_permit_pending(request: Request) -> Response:
    try:
        runtime, service = await _device(request)
        return JSONResponse(await runtime.credential_permits.pending(service), headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post("/api/v1/vault/delegate/permit")
async def credential_permit_confirm(request: Request) -> Response:
    try:
        runtime, service = await _device(request)
        await runtime.credential_permits.confirm(service, await _json(request))
        return Response(status_code=204, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.get("/api/v1/vault/delegate/status")
async def delegate_status(request: Request) -> Response:
    try:
        runtime, vault = await _delegate_owner(request)
        await runtime.delegate.reconcile_notices(vault)
        status = await runtime.delegate.status(await runtime.delegate.get(vault), vault=vault)
        inbox = await runtime.delegate.inbox(vault)
        return JSONResponse(status | {"inbox": inbox}, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post("/api/v1/vault/delegate/revoke")
async def delegate_revoke(request: Request) -> Response:
    try:
        runtime, vault = await _delegate_owner(request)
        row = await runtime.delegate.get(vault)
        if row is None:
            raise VaultProtocolError("delegate_setup_required")
        complete = await runtime.revoke_delegate(vault, row["sequence"])
        return JSONResponse({"state": "revoked" if complete else "revoking"}, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post("/api/v1/vault/delegate/cancel-waiting")
async def delegate_cancel_waiting(request: Request) -> Response:
    try:
        runtime, vault = await _delegate_owner(request)
        return JSONResponse(
            {"cancelled": await runtime.delegate.cancel_waiting(vault)}, headers=_HEADERS
        )
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post("/api/v1/vault/delegate/wake")
async def delegate_wake(request: Request) -> Response:
    try:
        accepted = await accept_wake(_runtime(request), await _json(request))
        return Response(status_code=204 if accepted else 410, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post("/api/v1/vault/delegate/expiry")
async def delegate_expiry(request: Request) -> Response:
    try:
        runtime = _runtime(request)
        accepted = await runtime.delegate.accept_expiry(await _json(request))
        return Response(status_code=204 if accepted else 410, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post("/api/v1/vault/delegate/stop")
async def delegate_stop(request: Request) -> Response:
    try:
        runtime = _runtime(request)
        now = monotonic()
        hits = getattr(runtime, "_revoke_code_attempts", [])
        hits = [started for started in hits if now - started < 60]
        if len(hits) >= 12:
            raise VaultProtocolError("rate_limited")
        runtime._revoke_code_attempts = hits + [now]
        item = await runtime.store.installation()
        if item is None:
            raise VaultProtocolError("unauthorized")
        panel_origin(request.headers.getlist("origin"), pins_of(item).get("origin"))
        body = await _json(request)
        if not isinstance(body, dict) or set(body) != {"code"}:
            raise VaultProtocolError("unauthorized")
        try:
            code = b64u_decode(body["code"], field="code", length=32)
        except VaultProtocolError:
            raise VaultProtocolError("unauthorized") from None
        current = await runtime.delegate.get(item["vault_id"])
        if current is None:
            raise VaultProtocolError("unauthorized")
        complete = await runtime.revoke_delegate(item["vault_id"], current["sequence"], code=code)
        return JSONResponse({"state": "revoked" if complete else "revoking"}, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post(vault_path("device_session"))
async def device_session(request: Request) -> Response:
    return await _post(request, lambda runtime, body: runtime.pairing.device_session(body))


@router.post(vault_path("push_registration"))
async def push_registration(request: Request) -> Response:
    return await _post(
        request,
        lambda runtime, body: runtime.pairing.push_registration(
            body, bearer_hash(request), request.headers.getlist("origin")
        ),
    )


@router.post(vault_path("control"))
async def control(request: Request) -> Response:
    try:
        body = await _json(request)
        runtime = _runtime(request)
        origins = request.headers.getlist("origin")
        if len(origins) > 1:
            raise VaultProtocolError("unauthorized")
        token = bearer_hash(request) if request.headers.getlist("authorization") else None
        signed, target, (vault_id, epoch, generation), changed = await runtime.pairing.control(
            body, token_hash=token, origin=origins[0] if origins else None
        )
        outcome = await runtime.apply_control(
            vault_id=vault_id,
            epoch=epoch,
            generation=generation,
            state=target,
            next_epoch=signed["next_epoch"],
            duplicate=not changed,
        )
        if outcome == "stale":
            raise VaultProtocolError("stale_generation")
        current = await runtime.store.installation()
        if current is None:
            raise VaultProtocolError("unpaired")
        return JSONResponse(
            {"state": current["state"], "epoch": current["epoch"]}, headers=_HEADERS
        )
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post(vault_path("sign_out"))
async def sign_out(request: Request) -> Response:
    """End this caller's session on the server, not just in the browser."""
    try:
        token = bearer_hash(request)
        await _runtime(request).store.revoke_session(token)
        response = Response(status_code=204, headers=_HEADERS)
        if request.cookies.get(_PANEL_COOKIE) == request.headers["authorization"].partition(" ")[2]:
            _panel_cookie(response)
        return response
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


async def _panel_lookup(request: Request, action) -> Response:
    try:
        runtime = _runtime(request)
        session = await runtime.store.active_session(bearer_hash(request), "panel")
        if session is None:
            raise VaultProtocolError("unauthorized")
        if session["state"] != "available":
            raise VaultProtocolError("locked")
        panel_origin(request.headers.getlist("origin"), runtime.serving().installation.origin)
        return JSONResponse(await action(runtime, session, await _json(request)), headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


@router.post(vault_path("provider_return"))
async def provider_return(request: Request) -> Response:
    async def lookup(runtime, session, body):
        if not isinstance(body, dict) or body.keys() != {"state"}:
            raise VaultProtocolError("bad_field")
        state = body["state"]
        b64u_decode(state, field="state", length=NONCE_BYTES)
        result = await ProviderStore.return_status(
            request.app.state.pool, sha256(state.encode("ascii")).hexdigest(), session["epoch"]
        )
        return {"result": result}

    return await _panel_lookup(request, lookup)


@router.post(vault_path("panel_receipt"))
async def panel_receipt(request: Request) -> Response:
    async def lookup(runtime, session, body):
        if not isinstance(body, dict) or body.keys() != {"id"} or not isinstance(body["id"], str):
            raise VaultProtocolError("bad_field")
        try:
            message_id = UUID(body["id"])
        except ValueError:
            raise VaultProtocolError("bad_field") from None
        if message_id.version != 4:
            raise VaultProtocolError("bad_field")
        token = sha256(b"web:" + message_id.bytes).digest()
        async with runtime.store.accepting() as conn:
            vault = session["vault_id"]
            await runtime.store.lock_ingress_installation(conn, vault)
            current = await VaultStore(conn).active_session(
                bearer_hash(request), "panel", for_delivery=True
            )
            if current is None or current["state"] != "available":
                raise VaultProtocolError("unauthorized")
            receipt = await runtime.store.ingress_receipt(conn, vault, token)
        return {"received": receipt is not None}

    return await _panel_lookup(request, lookup)


@router.post(vault_path("panel_intent"))
async def panel_intent(request: Request) -> Response:
    return await _post(
        request,
        lambda runtime, body: runtime.pairing.panel_intent(body, request.headers.getlist("origin")),
    )


@router.post(vault_path("panel_consent"))
async def panel_consent(request: Request) -> Response:
    return await _post(request, lambda runtime, body: runtime.pairing.panel_consent(body))


@router.post(vault_path("panel_token"))
async def panel_token(request: Request) -> Response:
    modes = request.query_params.getlist("persist")
    if modes and (len(modes) != 1 or modes[0] not in {"browser", "app"}):
        return _error(VaultProtocolError("bad_field"))
    persistence = modes[0] if modes else None
    if persistence != "browser":
        return await _post(
            request,
            lambda runtime, body: runtime.pairing.panel_token(
                body, request.headers.getlist("origin"), persistence=persistence
            ),
        )
    try:
        body = await _json(request)
        result = await _runtime(request).pairing.panel_token(
            body, request.headers.getlist("origin"), persistence=persistence
        )
        response = JSONResponse(result, headers=_HEADERS)
        _panel_cookie(response, result["token"])
        return response
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))
    except RecursionError:
        return _error(VaultProtocolError("malformed"))


@router.post(vault_path("ws_ticket"))
async def ws_ticket(request: Request) -> Response:
    try:
        runtime = _runtime(request)
        token = bearer_hash(request)
        session = await runtime.store.active_session(token, "panel")
        if session is None:
            raise VaultProtocolError("unauthorized")
        row = await runtime.store.installation()
        if row is None:
            raise VaultProtocolError("unpaired")
        origin = panel_origin(request.headers.getlist("origin"), pins_of(row).get("origin"))
        return JSONResponse(
            await runtime.pairing.ws_ticket(session_hash=token, row=row, origin=origin),
            headers=_HEADERS,
        )
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))
