"""Cloudflare authorization wire and bounded, pinned delegate transport."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_bytes
from time import time
from typing import Any

import httpx

from .errors import VaultProtocolError
from .schema import (
    MAX_SAFE_INTEGER,
    b64u_decode,
    b64u_encode,
    canonical_bytes,
    loads_strict,
    normalize_origin,
    validate_lease_grant,
    validate_refs,
    validate_use_case,
)
from .signing import RequestSigner, verify_pinned_es256

_MAX_WIRE = 32 * 1024
_COMMON = {"v", "type", "vault", "device", "epoch", "manifest_digest", "grant", "sequence"}
_AUTH_FIELDS = _COMMON | {
    "audience",
    "server",
    "delegate_signer",
    "delegate_recipient",
    "iat",
    "exp",
    "task_limit",
    "use_cases",
    "refs",
    "box",
}
_STATUS_FIELDS = {
    "v",
    "type",
    "vault",
    "request_digest",
    "server_time",
    "grant",
    "sequence",
    "exp",
    "task_limit",
    "used",
    "state",
}
_LEASE_EXTRA = {"grant", "sequence", "epk", "parent_exp"}
_DENIALS = {
    "bad_field",
    "bad_signature",
    "bad_scope",
    "expired_request",
    "stale_generation",
    "conflict",
    "authorization_expired",
    "authorization_exhausted",
    "authorization_revoked",
}


def digest(value: Any) -> str:
    return b64u_encode(sha256(canonical_bytes(value)).digest())


def fingerprint(public: bytes) -> str:
    return b64u_encode(sha256(public).digest())


def _exact(body: Any, keys: set[str], kind: str) -> None:
    if (
        not isinstance(body, dict)
        or set(body) != keys
        or type(body["v"]) is not int
        or body["v"] != 1
        or body["type"] != kind
    ):
        raise VaultProtocolError("bad_field")


def _integer(value: Any, minimum: int, maximum: int = MAX_SAFE_INTEGER) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise VaultProtocolError("bad_field")


def binding(body: dict) -> dict:
    return {field: body[field] for field in _COMMON - {"type"}}


def validate_authorization(body: dict, *, permit: bool = False) -> dict:
    kind = "delegate_permit" if permit else "delegate_authorization"
    _exact(body, _AUTH_FIELDS | ({"fingerprint"} if permit else set()), kind)
    if permit:
        b64u_decode(body["fingerprint"], field="fingerprint", length=32)
    for field in ("vault", "device", "grant"):
        b64u_decode(body[field], field=field, length=16)
    for field in ("manifest_digest", "server", "delegate_signer", "delegate_recipient"):
        b64u_decode(body[field], field=field, length=32)
    for field in ("epoch", "sequence", "iat"):
        _integer(body[field], 1)
    duration = 604800
    if permit:
        duration = 300 if body["use_cases"] == ["vault.migration"] else 90
    _integer(body["exp"], body["iat"] + 1, min(MAX_SAFE_INTEGER, body["iat"] + duration))
    if permit and body["task_limit"] != 1:
        raise VaultProtocolError("bad_scope")
    if body["task_limit"] is not None:
        _integer(body["task_limit"], 1, 100_000)
    refs = validate_refs(body["refs"])
    if len(refs) > 64:
        raise VaultProtocolError("bad_scope")
    use_cases = body["use_cases"]
    if (
        not isinstance(use_cases, list)
        or not 1 <= len(use_cases) <= 128
        or any(not isinstance(item, str) for item in use_cases)
        or use_cases != sorted(set(use_cases))
        or (permit and len(use_cases) != 1)
    ):
        raise VaultProtocolError("bad_scope")
    from .schema import USE_CASES

    allowed: set[str] = set()
    for use_case in use_cases:
        registered = USE_CASES.get(use_case)
        if registered is None or (
            registered[0] != "credential_write"
            and use_case not in {"vault.rotation", "vault.migration"}
            if permit
            else registered[0] in {"maintenance", "credential_write"}
            or use_case == "provider.oauth_callback"
        ):
            raise VaultProtocolError("bad_scope")
        allowed.update(validate_use_case(use_case, registered[0]))
    if any(cat not in allowed for cat, _ in refs):
        raise VaultProtocolError("bad_scope")
    if use_cases == ["vault.rotation"] and (len(refs) != 2 or refs[0][0] != refs[1][0]):
        raise VaultProtocolError("bad_scope")
    box = body["box"]
    if not isinstance(box, dict) or set(box) != {"enc", "ct"}:
        raise VaultProtocolError("bad_field")
    b64u_decode(box["enc"], field="box.enc", length=32)
    if not isinstance(box["ct"], str) or len(box["ct"]) > 10923:
        raise VaultProtocolError("bad_field")
    if not 16 <= len(b64u_decode(box["ct"], field="box.ct")) <= 8192:
        raise VaultProtocolError("bad_field")
    return body


def validate_lease(body: dict) -> None:
    if body.get("type") != "delegate_lease" or not body.keys() >= _LEASE_EXTRA:
        raise VaultProtocolError("bad_field")
    legacy_shape = {k: v for k, v in body.items() if k not in _LEASE_EXTRA}
    validate_lease_grant(legacy_shape | {"type": "lease_grant"})
    b64u_decode(body["grant"], field="grant", length=16)
    b64u_decode(body["epk"], field="epk", length=32)
    _integer(body["sequence"], 1)
    _integer(body["parent_exp"], body["exp"])
    if len(body["refs"]) > 64:
        raise VaultProtocolError("bad_scope")


@dataclass(frozen=True)
class DelegatePins:
    origin: str
    signer: bytes
    recipient: bytes

    @classmethod
    def parse(cls, origin: str, signer: str, recipient: str) -> DelegatePins:
        return cls(
            normalize_origin(origin),
            b64u_decode(signer, field="delegate signer", length=65),
            b64u_decode(recipient, field="delegate recipient", length=32),
        )


class CloudflareDelegate:
    def __init__(self, pins: DelegatePins, signer: RequestSigner, http: httpx.AsyncClient) -> None:
        self.pins = pins
        self.signer = signer
        self.http = http

    async def _call(self, route: str, envelope: dict) -> dict:
        payload = canonical_bytes(envelope)
        if len(payload) > _MAX_WIRE:
            raise VaultProtocolError("bad_field")
        vault = envelope["body"]["vault"]
        b64u_decode(vault, field="vault", length=16)
        try:
            async with (
                asyncio.timeout(2),
                self.http.stream(
                    "POST",
                    f"{self.pins.origin}/v1/{vault}/{route}",
                    content=payload,
                    headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
                    timeout=httpx.Timeout(2, connect=1),
                    follow_redirects=False,
                ) as response,
            ):
                if response.status_code in {429, 503, 504}:
                    hint = response.headers.get("Retry-After", "")
                    seconds = (
                        int(hint) if hint.isascii() and hint.isdecimal() and len(hint) <= 5 else 0
                    )
                    raise VaultProtocolError("delegate_unavailable", retry_after=seconds)
                received = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=4096):
                    received.extend(chunk)
                    if len(received) > _MAX_WIRE:
                        raise VaultProtocolError("delegate_unavailable")
                doc = loads_strict(bytes(received))
                if response.status_code != 200:
                    code = doc.get("error") if isinstance(doc, dict) else None
                    raise VaultProtocolError(
                        code
                        if isinstance(code, str) and code in _DENIALS
                        else "delegate_unavailable"
                    )
        except (TimeoutError, httpx.HTTPError):
            raise VaultProtocolError("delegate_unavailable") from None
        return verify_pinned_es256(doc, pinned_public=self.pins.signer)

    async def activate(self, envelope: dict, *, permit: bool = False) -> dict:
        request = validate_authorization(envelope["body"], permit=permit)
        return self._status(await self._call("permit" if permit else "activate", envelope), request)

    async def issue(
        self, request: dict, authorization: dict, *, job: str, job_fingerprint: str, renew: bool
    ) -> dict:
        route = "permit_issue" if authorization.get("permit") else ("renew" if renew else "issue")
        body = (
            request
            | binding(authorization)
            | {
                "type": f"delegate_{route}",
                "job": job,
                "fingerprint": job_fingerprint,
            }
        )
        reply = await self._call(route, self.signer.sign_delegate(body))
        validate_lease(reply)
        matched = binding(body) | {
            field: body[field] for field in ("boot", "task", "request", "nonce", "refs", "epk")
        }
        if (
            any(reply[field] != value for field, value in matched.items())
            or reply["request_digest"] != digest(body)
            or reply["parent_exp"] != authorization["exp"]
            or reply["exp"] > body["iat"] + body["ttl"]
            or reply["iat"] >= body["accept_until"]
            or reply["iat"] < body["iat"] - 15
        ):
            raise VaultProtocolError("bad_scope")
        return reply

    async def register_wake(
        self,
        authorization: dict,
        *,
        revision: int,
        due: int | None,
        nonce: bytes,
    ) -> dict:
        request = binding(authorization) | {
            "type": "delegate_register",
            "revision": revision,
            "due": due,
            "nonce": b64u_encode(nonce),
        }
        return self._status(
            await self._call("register", self.signer.sign_delegate(request)), request
        )

    async def control(self, route: str, authorization: dict, **fields: str) -> dict:
        if route not in {"status", "finish", "revoke", "permit_status", "permit_finish"}:
            raise ValueError("unknown delegate control")
        request = (
            binding(authorization)
            | fields
            | {
                "type": f"delegate_{route}",
                "iat": int(time()),
                "nonce": b64u_encode(token_bytes(32)),
            }
        )
        return self._status(await self._call(route, self.signer.sign_delegate(request)), request)

    def _status(self, reply: dict, request: dict) -> dict:
        _exact(reply, _STATUS_FIELDS, "delegate_status")
        _integer(reply["server_time"], 1)
        _integer(reply["used"], 0)
        _integer(reply["sequence"], 0)
        if reply["exp"] is not None:
            _integer(reply["exp"], 0)
        if reply["task_limit"] is not None:
            _integer(reply["task_limit"], 1, 100_000)
            if reply["used"] > reply["task_limit"]:
                raise VaultProtocolError("bad_field")
        if (
            reply["request_digest"] != digest(request)
            or reply["vault"] != request["vault"]
            or reply["state"] not in {"setup_required", "active", "exhausted", "expired", "revoked"}
        ):
            raise VaultProtocolError("bad_scope")
        return reply
