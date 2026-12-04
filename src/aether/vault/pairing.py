"""Pairing, scoped sessions, owner consent and device controls.

Every entry point here either presents a single-use ticket, proves possession
of the pinned device signer, or presents a fresh challenge. Nothing returns a
key, a fingerprint or an identifier from rejected input: a refusal is the
closed ``{code}`` catalog entry and nothing else. Rate buckets are
process-local and bounded.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from hashlib import sha256
from secrets import token_bytes
from typing import Any

from .errors import VaultProtocolError
from .policy import policy
from .schema import (
    DIGEST_BYTES,
    ID_BYTES,
    NONCE_BYTES,
    P256_PUBLIC_BYTES,
    PANEL_ORIGINS,
    SHELL_ORIGIN,
    b64u_decode,
    b64u_encode,
    canonical_bytes,
    loads_strict,
    normalize_origin,
    validate_challenge_request,
    validate_envelope,
    validate_pair_request,
    validate_panel_intent_request,
    validate_panel_token_request,
    validate_token_payload,
)
from .signing import verify_es256, verify_recovery
from .store import VaultStore

_MAX_BUCKETS = 4096
_CONTROL_STATES = {"enable": "available", "lock": "locked", "retire": "revoked"}


class _Buckets:
    """A bounded token bucket: ``rate`` per minute with a ``burst`` ceiling."""

    def __init__(self, rate: int, burst: int, clock: Callable[[], float]) -> None:
        self._rate = rate / 60.0
        self._burst = float(burst)
        self._clock = clock
        self._state: dict[bytes, tuple[float, float]] = {}

    def take(self, key: bytes) -> bool:
        now = self._clock()
        tokens, stamp = self._state.get(key, (self._burst, now))
        tokens = min(self._burst, tokens + (now - stamp) * self._rate)
        if len(self._state) >= _MAX_BUCKETS and key not in self._state:
            self._state = {
                item: (value + (now - age) * self._rate, now)
                for item, (value, age) in self._state.items()
                if value + (now - age) * self._rate < self._burst
            }
            if len(self._state) >= _MAX_BUCKETS:
                self._state.clear()
        if tokens < 1:
            self._state[key] = (tokens, now)
            return False
        self._state[key] = (tokens - 1, now)
        return True


def pins_of(row: Any) -> dict[str, Any]:
    try:
        pins = loads_strict(row["pins"])
    except (VaultProtocolError, KeyError, TypeError):
        raise VaultProtocolError("unavailable") from None
    if not isinstance(pins, dict):
        raise VaultProtocolError("unavailable")
    return pins


def _phone_public(pins: dict[str, Any]) -> bytes:
    return b64u_decode(pins.get("phone_pub"), field="phone_pub", length=P256_PUBLIC_BYTES)


def verified_manifest(row: Any) -> dict:
    pins = pins_of(row)
    phone = b64u_decode(pins.get("phone_pub"), field="phone_pub", length=P256_PUBLIC_BYTES)
    kid = pins.get("server_kid")
    b64u_decode(kid, field="server_kid", length=DIGEST_BYTES)
    manifest = verify_es256(
        loads_strict(row["manifest"]), pinned_public=phone, expected_type="manifest"
    )
    if (
        sha256(canonical_bytes(manifest)).digest() != row["digest"]
        or manifest["vault"] != b64u_encode(row["vault_id"])
        or manifest["device"] != b64u_encode(row["device_id"])
        or manifest["epoch"] > row["epoch"]
        or manifest["revision"] != row["revision"]
    ):
        raise VaultProtocolError("stale_manifest")
    return manifest


def _claimed_phone(envelope: Any) -> bytes:
    """The candidate device key an enrollment envelope signs with."""
    body = envelope.get("body") if isinstance(envelope, dict) else None
    if not isinstance(body, dict):
        raise VaultProtocolError("bad_field")
    return b64u_decode(body.get("phone_pub"), field="phone_pub", length=P256_PUBLIC_BYTES)


def panel_origin(origins: list[str], pinned: str | None) -> str:
    """The browser origin of a panel request: exactly one, and a known one."""
    if len(origins) != 1:
        raise VaultProtocolError("unauthorized")
    origin = origins[0]
    if origin == pinned or origin in PANEL_ORIGINS:
        return origin
    raise VaultProtocolError("unauthorized")


def device_origin(origins: Sequence[str], pinned: str | None) -> None:
    """The native device sends no Origin; a browser one must match the pin."""
    if len(origins) > 1 or (origins and origins[0] != pinned):
        raise VaultProtocolError("unauthorized")


class PairingService:
    def __init__(
        self,
        store: VaultStore,
        signer_kid: str | None,
        *,
        wall: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._signer_kid = signer_kid
        self._wall = wall
        rules = policy()
        self._challenges = _Buckets(rules.rate_per_minute, rules.rate_burst, monotonic)
        self._intents = _Buckets(rules.rate_per_minute, rules.rate_burst, monotonic)
        self._restores = _Buckets(rules.rate_per_minute, rules.rate_burst, monotonic)
        self._pairings = _Buckets(rules.rate_per_minute, rules.rate_burst, monotonic)

    # -- helpers -----------------------------------------------------------

    def _fresh(self, body: dict[str, Any]) -> None:
        rules = policy()
        now = int(self._wall())
        if (
            not body["iat"] - rules.accept_window_seconds
            <= now
            <= body["iat"] + rules.clock_skew_seconds
        ):
            raise VaultProtocolError("expired_challenge")

    async def _installation(self) -> Any:
        row = await self._store.installation()
        if row is None:
            raise VaultProtocolError("unpaired")
        return row

    async def _session(self, kind: str, row: Any, *, persistent: bool = False) -> dict[str, Any]:
        lifetime = policy().device_session_seconds
        token = token_bytes(NONCE_BYTES)
        expires = int(self._wall()) + lifetime
        await self._store.create_session(
            session_hash=sha256(token).digest(),
            vault_id=bytes(row["vault_id"]),
            device_id=bytes(row["device_id"]),
            kind=kind,
            epoch=row["epoch"],
            expires_at=None if persistent else datetime.fromtimestamp(expires, tz=UTC),
        )
        if persistent:
            return {"token": b64u_encode(token), "persistent": True}
        return validate_token_payload({"token": b64u_encode(token), "expires": expires})

    # -- pairing -----------------------------------------------------------

    async def pair(self, request: Any) -> dict[str, Any]:
        """Install the genesis pairing authorized by one single-use ticket."""
        if self._signer_kid is None:
            raise VaultProtocolError("unavailable")
        data = validate_pair_request(request)
        ticket = b64u_decode(data["ticket"], field="ticket", length=NONCE_BYTES)
        if not self._pairings.take(b"pair"):
            raise VaultProtocolError("rate_limited")
        phone_public = _claimed_phone(data["signed"])
        body = verify_es256(data["signed"], pinned_public=phone_public, expected_type="pair")
        manifest = verify_es256(
            data["manifest"], pinned_public=phone_public, expected_type="manifest"
        )
        if body["server_kid"] != self._signer_kid:
            raise VaultProtocolError("bad_signature")
        digest = sha256(canonical_bytes(manifest)).digest()
        if b64u_decode(body["manifest_digest"], field="manifest_digest", length=32) != digest:
            raise VaultProtocolError("bad_field")
        if (
            manifest["vault"] != body["vault"]
            or manifest["device"] != body["device"]
            or manifest["epoch"] != body["epoch"]
            or manifest["revision"] != 1
        ):
            raise VaultProtocolError("bad_field")
        vault_id = b64u_decode(body["vault"], field="vault", length=ID_BYTES)
        device_id = b64u_decode(body["device"], field="device", length=ID_BYTES)
        origin = normalize_origin(body["origin"])
        installed = await self._store.pair(
            ticket_hash=sha256(ticket).digest(),
            vault_id=vault_id,
            device_id=device_id,
            digest=digest,
            manifest=canonical_bytes(data["manifest"]),
            pins=canonical_bytes(
                {
                    "origin": origin,
                    "phone_pub": b64u_encode(phone_public),
                    "server_kid": body["server_kid"],
                    "recovery_public": manifest["recovery_public"],
                    "recovery_verify": manifest["recovery_verify"],
                }
            ),
            origin=origin,
            server_kid=body["server_kid"],
        )
        if not installed:
            raise VaultProtocolError("conflict")
        return await self._session("device", await self._installation())

    # -- challenges and device sessions ------------------------------------

    async def verify_restore(self, request: Any, origins: list[str]) -> tuple[Any, dict]:
        if not isinstance(request, dict) or set(request) != {"signed", "recovery", "manifest"}:
            raise VaultProtocolError("bad_field")
        if not self._restores.take(b"restore"):
            raise VaultProtocolError("rate_limited")
        row = await self._installation()
        pins = pins_of(row)
        device_origin(origins, pins.get("origin"))
        if self._signer_kid is None or self._signer_kid != pins.get("server_kid"):
            raise VaultProtocolError("unavailable")
        current = verified_manifest(row)
        for field in ("recovery_public", "recovery_verify"):
            if pins.get(field, current[field]) != current[field]:
                raise VaultProtocolError("stale_manifest")

        candidate, _, _ = validate_envelope(request["signed"])
        phone = b64u_decode(
            candidate.get("new_phone_pub"), field="new_phone_pub", length=P256_PUBLIC_BYTES
        )
        body = verify_es256(request["signed"], pinned_public=phone, expected_type="restore")
        if (
            body["vault"] != b64u_encode(row["vault_id"])
            or body["epoch"] != row["epoch"]
            or body["previous_digest"] != b64u_encode(row["digest"])
            or body["device"] == b64u_encode(row["device_id"])
            or phone == _phone_public(pins)
        ):
            raise VaultProtocolError("conflict")
        self._fresh(body)
        recovery = b64u_decode(current["recovery_verify"], field="recovery_verify", length=32)
        if canonical_bytes(
            verify_recovery(request["recovery"], pinned_public=recovery)
        ) != canonical_bytes(body):
            raise VaultProtocolError("bad_signature")
        manifest = verify_es256(request["manifest"], pinned_public=phone, expected_type="manifest")
        digest = sha256(canonical_bytes(manifest)).digest()
        if (
            body["new_manifest_digest"] != b64u_encode(digest)
            or manifest["previous_digest"] != body["previous_digest"]
            or manifest["vault"] != body["vault"]
            or manifest["device"] != body["device"]
            or manifest["epoch"] != body["epoch"] + 1
            or manifest["revision"] != current["revision"] + 1
        ):
            raise VaultProtocolError("bad_field")
        for field in ("recovery_public", "recovery_verify", "ingress_public"):
            if manifest[field] != current[field]:
                raise VaultProtocolError("bad_field")
        for field in ("entries", "historical_lookups"):
            old, new = current.get(field, []), manifest.get(field, [])
            if len(old) != len(new):
                raise VaultProtocolError("bad_field")
            for before, after in zip(old, new, strict=True):
                if before["wrap"] == after["wrap"] or any(
                    value != after[key] for key, value in before.items() if key != "wrap"
                ):
                    raise VaultProtocolError("bad_field")
        retired_signer = sha256(_phone_public(pins)).digest()
        pins.update(
            phone_pub=body["new_phone_pub"],
            recovery_public=current["recovery_public"],
            recovery_verify=current["recovery_verify"],
        )
        return row, {
            "challenge": sha256(b64u_decode(body["challenge"], field="challenge")).digest(),
            "device_id": b64u_decode(body["device"], field="device"),
            "signer_id": sha256(phone).digest(),
            "retired_signer": retired_signer,
            "digest": digest,
            "manifest": canonical_bytes(request["manifest"]),
            "pins": canonical_bytes(pins),
        }

    async def replacement_session(self, row: Any, device: bytes) -> dict[str, Any]:
        return await self._session(
            "device",
            {
                "vault_id": row["vault_id"],
                "device_id": device,
                "epoch": row["epoch"] + 1,
            },
        )

    async def challenge(
        self, request: Any, *, server_public: str | None = None, origins: Sequence[str] = ()
    ) -> dict[str, Any]:
        data = validate_challenge_request(request)
        device = b64u_decode(data["device"], field="device", length=ID_BYTES)
        vault = b64u_decode(data["vault"], field="vault", length=ID_BYTES)
        restore = data["purpose"] == "restore"
        if not self._challenges.take(vault if restore else vault + device):
            raise VaultProtocolError("rate_limited")
        # Mint the challenge against the installation's current epoch. A
        # control signed for an older base cannot consume it.
        row = await self._store.installation()
        if restore:
            if row is None or row["vault_id"] != vault or server_public is None:
                raise VaultProtocolError("unauthorized")
            pins = pins_of(row)
            device_origin(origins, pins.get("origin"))
            if pins.get("server_kid") != self._signer_kid:
                raise VaultProtocolError("unavailable")
        epoch = row["epoch"] if row is not None else 0
        raw = token_bytes(NONCE_BYTES)
        lifetime = policy().challenge_seconds
        await self._store.create_challenge(
            challenge_hash=sha256(raw).digest(),
            vault_id=vault,
            device_id=device,
            purpose=data["purpose"],
            epoch=epoch,
            expires_at=datetime.fromtimestamp(int(self._wall()) + lifetime, tz=UTC),
        )
        result = {"challenge": b64u_encode(raw), "expires": int(self._wall()) + lifetime}
        if restore:
            result.update(
                epoch=epoch,
                revision=row["revision"],
                digest=b64u_encode(row["digest"]),
                server_public=server_public,
            )
        return result

    async def device_session(self, envelope: Any) -> dict[str, Any]:
        row = await self._installation()
        body = verify_es256(
            envelope,
            pinned_public=_phone_public(pins_of(row)),
            expected_type="device_session",
        )
        if (
            body["vault"] != b64u_encode(row["vault_id"])
            or body["device"] != b64u_encode(row["device_id"])
            or body["epoch"] != row["epoch"]
            or row["state"] not in ("locked", "available")
        ):
            raise VaultProtocolError("stale_generation")
        self._fresh(body)
        consumed = await self._store.consume_challenge(
            sha256(b64u_decode(body["challenge"], field="challenge", length=NONCE_BYTES)).digest(),
            vault_id=bytes(row["vault_id"]),
            device_id=bytes(row["device_id"]),
            purpose="device_session",
            epoch=body["epoch"],
        )
        if consumed is None:
            raise VaultProtocolError("expired_challenge")
        return await self._session("device", row)

    async def push_registration(self, envelope: Any, token: bytes, origins: list[str]) -> None:
        session = await self._store.device_session(token)
        if session is None:
            raise VaultProtocolError("unauthorized")
        row = await self._installation()
        pins = pins_of(row)
        device_origin(origins, pins.get("origin"))
        body = verify_es256(
            envelope, pinned_public=_phone_public(pins), expected_type="push_registration"
        )
        if (
            body["vault"] != b64u_encode(session["vault_id"])
            or body["device"] != b64u_encode(session["device_id"])
            or body["epoch"] != session["epoch"]
        ):
            raise VaultProtocolError("stale_generation")
        provider = body["provider"]
        if provider == "apns":
            raise VaultProtocolError("bad_field")
        self._fresh(body)
        challenge = sha256(b64u_decode(body["challenge"], field="challenge", length=NONCE_BYTES))
        await self._store.register_fcm(
            token,
            session,
            challenge.digest(),
            body["registration"],
            notices=provider.endswith("-notify"),
            direct=provider.startswith("fcm-device"),
        )

    # -- owner controls ----------------------------------------------------

    async def control(
        self, envelope: Any, *, token_hash: bytes | None, origin: str | None
    ) -> tuple[dict[str, Any], str, tuple[bytes, int, int], bool]:
        row = await self._installation()
        body = verify_es256(
            envelope, pinned_public=_phone_public(pins_of(row)), expected_type="control"
        )
        if origin is not None and origin != pins_of(row).get("origin"):
            raise VaultProtocolError("unauthorized")
        if body["op"] != "lock":
            session = (
                await self._store.device_session(token_hash) if token_hash is not None else None
            )
            if session is None or any(
                session[field] != row[field]
                for field in ("vault_id", "device_id", "epoch", "generation")
            ):
                raise VaultProtocolError("unauthorized")
        target = _CONTROL_STATES[body["op"]]
        snapshot = (bytes(row["vault_id"]), row["epoch"], row["generation"])
        if body["vault"] != b64u_encode(row["vault_id"]) or body["device"] != b64u_encode(
            row["device_id"]
        ):
            raise VaultProtocolError("stale_generation")
        if body["next_epoch"] == row["epoch"] and row["state"] == target:
            return body, target, snapshot, False
        if body["epoch"] != row["epoch"]:
            raise VaultProtocolError("stale_generation")
        self._fresh(body)
        if not self._challenges.take(bytes(row["vault_id"]) + bytes(row["device_id"])):
            raise VaultProtocolError("rate_limited")
        consumed = await self._store.consume_challenge(
            sha256(b64u_decode(body["challenge"], field="challenge", length=NONCE_BYTES)).digest(),
            vault_id=bytes(row["vault_id"]),
            device_id=bytes(row["device_id"]),
            purpose="control",
            epoch=body["epoch"],
        )
        if consumed is None:
            raise VaultProtocolError("expired_challenge")
        return body, target, snapshot, True

    # -- panel consent -----------------------------------------------------

    async def panel_intent(self, request: Any, origins: list[str]) -> dict[str, Any]:
        row = await self._installation()
        origin = panel_origin(origins, pins_of(row).get("origin"))
        if row["state"] != "available":
            raise VaultProtocolError("locked")
        data = validate_panel_intent_request(request)
        if not self._intents.take(bytes(row["vault_id"]) + origin.encode("ascii")):
            raise VaultProtocolError("rate_limited")
        challenge_hash = b64u_decode(data["challenge_hash"], field="challenge_hash", length=32)
        lifetime = policy().panel_intent_seconds
        await self._store.create_panel_intent(
            intent_hash=sha256(challenge_hash[:ID_BYTES]).digest(),
            vault_id=bytes(row["vault_id"]),
            epoch=row["epoch"],
            challenge_hash=challenge_hash,
            expires_at=datetime.fromtimestamp(int(self._wall()) + lifetime, tz=UTC),
        )
        return {"intent": b64u_encode(challenge_hash), "expires": int(self._wall()) + lifetime}

    async def panel_consent(self, envelope: Any) -> None:
        row = await self._installation()
        body = verify_es256(
            envelope, pinned_public=_phone_public(pins_of(row)), expected_type="panel_consent"
        )
        if (
            body["vault"] != b64u_encode(row["vault_id"])
            or body["device"] != b64u_encode(row["device_id"])
            or body["epoch"] != row["epoch"]
        ):
            raise VaultProtocolError("stale_generation")
        if row["state"] != "available":
            raise VaultProtocolError("locked")
        self._fresh(body)
        consented = await self._store.consent_panel_intent(
            intent_hash=sha256(
                b64u_decode(body["intent"], field="intent", length=ID_BYTES)
            ).digest(),
            challenge_hash=b64u_decode(body["challenge_hash"], field="challenge_hash", length=32),
            vault_id=bytes(row["vault_id"]),
            epoch=row["epoch"],
        )
        if not consented:
            raise VaultProtocolError("conflict")

    async def panel_token(
        self, request: Any, origins: list[str], *, persistence: str | None = None
    ) -> dict[str, Any]:
        row = await self._installation()
        pinned = pins_of(row).get("origin")
        origin = panel_origin(origins, pinned)
        if persistence is not None and (
            (persistence == "browser" and origin != pinned)
            or (persistence == "app" and origin != SHELL_ORIGIN)
        ):
            raise VaultProtocolError("unauthorized")
        data = validate_panel_token_request(request)
        if row["state"] != "available":
            raise VaultProtocolError("locked")
        consumed = await self._store.consume_panel_intent(
            intent_hash=sha256(
                b64u_decode(data["intent"], field="intent", length=ID_BYTES)
            ).digest(),
            challenge_hash=sha256(
                b64u_decode(data["secret"], field="secret", length=NONCE_BYTES)
            ).digest(),
            vault_id=bytes(row["vault_id"]),
            epoch=row["epoch"],
        )
        if not consumed:
            raise VaultProtocolError("unauthorized")
        return await self._session("panel", row, persistent=persistence is not None)

    # -- socket tickets ----------------------------------------------------

    async def ws_ticket(self, *, session_hash: bytes, row: Any, origin: str) -> dict[str, Any]:
        if row["state"] != "available":
            raise VaultProtocolError("locked")
        ticket = token_bytes(NONCE_BYTES)
        lifetime = policy().ws_ticket_seconds
        await self._store.create_ws_ticket(
            ticket_hash=sha256(ticket).digest(),
            session_hash=session_hash,
            vault_id=bytes(row["vault_id"]),
            epoch=row["epoch"],
            origin=origin,
            expires_at=datetime.fromtimestamp(int(self._wall()) + lifetime, tz=UTC),
        )
        return {"ticket": b64u_encode(ticket), "expires": int(self._wall()) + lifetime}
