"""Device-only lease endpoints. Callback ciphertext never leaves these routes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from hashlib import sha256
from uuid import UUID

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..providers.store import ProviderStore
from .errors import VaultProtocolError
from .fcm import WAKE_RELAY_PATH
from .pairing import device_origin, panel_origin, pins_of, verified_manifest
from .runtime import STORAGE_ERRORS, VaultRuntime
from .schema import (
    ID_BYTES,
    MEDIA_TYPE,
    NONCE_BYTES,
    b64u_decode,
    b64u_encode,
    loads_strict,
    validate_fcm_device_token,
    vault_path,
)
from .scope import VaultError
from .store import VaultStore

router = APIRouter()
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_MAX_ENVELOPE_BYTES = 128 * 1024
_LEASE_BATCH_LIMIT = 6
_LEASE_BATCH_WINDOW = 0.04
_WAKE_POLL_WAIT = 3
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


@router.post(WAKE_RELAY_PATH)
async def wake_relay(request: Request) -> Response:
    relay = getattr(request.app.state, "wake_relay", None)
    if relay is None:
        return _error(VaultProtocolError("unavailable"))
    direct = request.headers.get("x-aether-wake-target") == "device"
    try:
        if direct:
            authorization = request.headers.getlist("authorization")
            if len(authorization) != 1 or not authorization[0].startswith("Bearer "):
                raise VaultProtocolError("unauthorized")
            target = validate_fcm_device_token(authorization[0][7:])
        else:
            bearer_hash(request)
            target = request.headers["authorization"].partition(" ")[2]
    except VaultProtocolError as error:
        return _error(error)
    source = request.client.host if request.client else ""
    if not relay.admit(source, target):
        return _error(VaultProtocolError("rate_limited"))
    try:
        notice = request.headers.get("x-aether-wake") == "notice"
        if direct:
            await relay.send(target, notice=notice, direct=True)
        elif notice:
            await relay.send(target, notice=True)
        else:
            await relay.send(target)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return _error(VaultProtocolError("unavailable"))
    return Response(status_code=204, headers=_HEADERS)


@router.get(vault_path("status"))
async def status(request: Request) -> Response:
    runtime: VaultRuntime = request.app.state.vault_runtime
    try:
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
        return JSONResponse(body, headers=_HEADERS)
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
            headers=_HEADERS,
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


async def _pending_body(request: Request) -> bytes | None:
    runtime, service = await _device(request)
    skip = request.headers.get("x-aether-skip-request")
    if skip is not None:
        b64u_decode(skip, field="request", length=ID_BYTES)
    batch = request.headers.get("x-aether-lease-batch") == "1"
    prefer = request.headers.get("prefer")
    wait = runtime.pending_wait
    if prefer == "wait=0":
        wait = 0
    elif prefer == "wait=3":
        wait = min(wait, _WAKE_POLL_WAIT)

    async def collect() -> bytes | None:
        if not batch:
            return await service.pending(skip=skip)
        items = await service.pending_batch(skip=skip, limit=_LEASE_BATCH_LIMIT)
        if len(items) == 1:
            await asyncio.sleep(_LEASE_BATCH_WINDOW)
            _, current = await _device(request)
            if current is not service:
                raise VaultProtocolError("stale_generation")
            items = await service.pending_batch(skip=skip, limit=_LEASE_BATCH_LIMIT)
        return b'{"requests":[' + b",".join(items) + b"]}" if items else None

    if not wait:
        return await collect()
    if runtime.pending_poll.locked():
        raise VaultProtocolError("conflict")
    async with runtime.pending_poll:
        clock = asyncio.get_running_loop().time
        deadline = clock() + wait
        disconnect = asyncio.create_task(wait_for_disconnect(request))
        try:
            while True:
                changed = service.pending_changed
                body = await collect()
                remaining = deadline - clock()
                if body is not None or remaining <= 0 or disconnect.done():
                    return body if not disconnect.done() else None
                change = asyncio.create_task(changed.wait())
                try:
                    await asyncio.wait(
                        (change, disconnect),
                        timeout=min(remaining, 1),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    change.cancel()
                    with suppress(asyncio.CancelledError):
                        await change
                if disconnect.done():
                    return None
                _, current = await _device(request)
                if current is not service:
                    raise VaultProtocolError("stale_generation")
        finally:
            disconnect.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect


@router.get(vault_path("pending"))
async def pending(request: Request) -> Response:
    try:
        body = await _pending_body(request)
        if body is None:
            return Response(status_code=204, headers=_HEADERS)
        return Response(body, media_type=MEDIA_TYPE, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


async def _callback(request: Request, kind: str) -> Response:
    try:
        await _device(request)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != MEDIA_TYPE:
            raise VaultProtocolError("malformed")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > _MAX_ENVELOPE_BYTES:
                raise VaultProtocolError("malformed")
            raw.extend(chunk)
        try:
            envelope = loads_strict(raw.decode("utf-8"))
        except VaultProtocolError:
            raise
        except (ValueError, RecursionError):
            raise VaultProtocolError("malformed") from None
        _, service = await _device(request)
        await service.callback(envelope, kind=kind)
        return Response(status_code=204, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except RecursionError:
        return _error(VaultProtocolError("malformed"))
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))
    except VaultError:
        return _error(VaultProtocolError("category_unavailable"))


@router.post(vault_path("grant"))
async def grant(request: Request) -> Response:
    return await _callback(request, "lease_grant")


@router.post(vault_path("deny"))
async def deny(request: Request) -> Response:
    return await _callback(request, "lease_denied")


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


@router.post(vault_path("lease_callbacks"))
async def lease_callbacks(request: Request) -> Response:
    try:
        await _device(request)
        body = await _json(request)
        callbacks = body.get("callbacks") if isinstance(body, dict) else None
        if not isinstance(callbacks, list) or not 1 <= len(callbacks) <= _LEASE_BATCH_LIMIT:
            raise VaultProtocolError("malformed")
        _, service = await _device(request)
        settled = []
        granted = False
        for envelope in callbacks:
            payload = envelope.get("body") if isinstance(envelope, dict) else None
            kind = payload.get("type") if isinstance(payload, dict) else None
            if kind not in ("lease_grant", "lease_denied"):
                settled.append(False)
                continue
            try:
                await service.callback(envelope, kind=kind)
            except VaultProtocolError as exc:
                settled.append(exc.code in {"conflict", "stale_generation", "expired_request"})
            except (VaultError, *STORAGE_ERRORS):
                settled.append(False)
            else:
                settled.append(True)
                granted = granted or kind == "lease_grant"
        return JSONResponse({"settled": settled, "granted": granted}, headers=_HEADERS)
    except VaultProtocolError as exc:
        return _error(exc)
    except STORAGE_ERRORS:
        return _error(VaultProtocolError("unavailable"))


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
async def rotation(request: Request) -> Response:
    async def apply(runtime, body):
        try:
            return await runtime.rotation.request(
                body, bearer_hash(request), request.headers.getlist("origin")
            )
        except VaultError:
            raise VaultProtocolError("category_unavailable") from None

    return await _post(request, apply)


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
