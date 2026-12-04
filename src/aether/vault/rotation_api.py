"""Single-use, boot-local maintenance grants for owner-signed rotations."""

from __future__ import annotations

import asyncio
import time
from hashlib import sha256
from secrets import token_bytes
from typing import TYPE_CHECKING, Any

from .errors import VaultProtocolError
from .native import NativeKeyHandle
from .native_grant import NativeBootKey, NativeIngressKey
from .pairing import device_origin, pins_of, verified_manifest
from .policy import policy
from .rotation import Rotation
from .schema import b64u_decode, b64u_encode, canonical_bytes
from .scope import KeyScope, ReservedWrites, VaultClosed
from .signing import RequestSigner, verify_es256

if TYPE_CHECKING:
    from .runtime import VaultRuntime
    from .store import ServingBoot


class Maintenance:
    """The recipient for one explicit owner interaction. Never serves background polls."""

    def __init__(self, rotation: Rotation, signer: RequestSigner, boot: ServingBoot) -> None:
        self.rotation = rotation
        self.boot = boot
        self.revoked = False
        self.recipient = NativeBootKey()
        now = int(time.time())
        rules = policy()
        self.accept = time.monotonic() + rules.accept_window_seconds
        self.expires = time.monotonic() + rules.grant_ceiling_seconds
        row = rotation.snapshot
        self.task = token_bytes(16)
        self.refs = [(rotation.category, rotation.old), (rotation.category, rotation.new)]
        self.body = {
            "v": 1,
            "type": "lease_request",
            "vault": b64u_encode(row["vault_id"]),
            "device": b64u_encode(row["device_id"]),
            "epoch": row["epoch"],
            "boot": b64u_encode(token_bytes(16)),
            "task": b64u_encode(self.task),
            "request": b64u_encode(token_bytes(16)),
            "nonce": b64u_encode(token_bytes(32)),
            "iat": now,
            "accept_until": now + rules.accept_window_seconds,
            "operation": "maintenance",
            "use_case": "vault.rotation",
            "refs": [{"cat": cat, "ver": ver} for cat, ver in self.refs],
            "ttl": rules.grant_ceiling_seconds,
            "epk": b64u_encode(self.recipient.public),
            "manifest_digest": b64u_encode(rotation.digest),
        }
        self.envelope = signer.sign_request(self.body)
        self.timeout = asyncio.get_running_loop().call_later(
            rules.accept_window_seconds, self.recipient.close
        )

    def close(self):
        self.timeout.cancel()
        self.recipient.close()

    def authenticate(self, envelope, phone: bytes) -> dict:
        if time.monotonic() >= self.accept:
            raise VaultProtocolError("expired_request")
        grant = verify_es256(envelope, pinned_public=phone, expected_type="lease_grant")
        if any(
            grant[key] != self.body[key]
            for key in (
                "vault",
                "device",
                "epoch",
                "boot",
                "task",
                "request",
                "nonce",
                "manifest_digest",
                "refs",
            )
        ) or grant["request_digest"] != b64u_encode(sha256(canonical_bytes(self.body)).digest()):
            raise VaultProtocolError("bad_scope")
        if (
            not self.body["iat"] - policy().clock_skew_seconds
            <= grant["iat"]
            <= int(time.time()) + policy().clock_skew_seconds
            or grant["exp"] != min(grant["iat"], self.body["iat"]) + self.body["ttl"]
            or grant["exp"] <= int(time.time())
        ):
            raise VaultProtocolError("expired_request")
        self.expires = min(self.expires, time.monotonic() + grant["exp"] - time.time())
        return grant

    def live(self) -> None:
        if self.revoked or self.boot.lost.is_set() or time.monotonic() >= self.expires:
            raise VaultClosed("the maintenance grant expired")

    async def scope(self, grant: dict, writes: ReservedWrites | None) -> KeyScope:
        self.live()
        slots = self.recipient.open_grant_slots(grant)
        try:
            handles = {}
            if self.rotation.category == "ingress":
                expected = {
                    item["ver"]: item["public"]
                    for item in self.rotation.manifest["body"]["ingress_public"]
                }
                for ref, slot in slots.items():
                    handle = NativeIngressKey(ref[1], slot)
                    handles[ref] = handle
                    if b64u_encode(handle.public_key()) != expected[ref[1]]:
                        raise VaultProtocolError("bad_field")
            else:
                handles = {
                    ref: NativeKeyHandle(
                        vault_id=self.rotation.vault,
                        cat=ref[0],
                        ver=ref[1],
                        slot=slot,
                        writes=writes if ref[1] == self.rotation.new else None,
                    )
                    for ref, slot in slots.items()
                }
            return KeyScope(
                vault_id=self.rotation.vault,
                task=self.task,
                operation="maintenance",
                handles=handles,
                guard=self.live,
            )
        except BaseException:
            for slot in slots.values():
                slot.close()
            raise


class RotationApi:
    def __init__(self, runtime: VaultRuntime, signer: RequestSigner | None) -> None:
        self._runtime = runtime
        self._signer = signer
        self._pending: Maintenance | None = None
        self._active: set[Maintenance] = set()

    def close(self):
        if self._pending is not None:
            self._pending.close()
            self._pending = None

    def retire_boot(self, boot: ServingBoot) -> None:
        if self._pending is not None and self._pending.boot is boot:
            self.close()
        for item in self._active:
            if item.boot is boot:
                item.revoked = True

    def fence(self, vault: bytes, epoch: int) -> None:
        pending = self._pending
        if pending is not None and (pending.rotation.vault, pending.body["epoch"]) == (
            vault,
            epoch,
        ):
            self.close()
        for item in self._active:
            if (item.rotation.vault, item.body["epoch"]) == (vault, epoch):
                item.revoked = True

    async def _owner(self, token: bytes, origins: list[str]):
        runtime = self._runtime
        store = runtime.store
        session = await store.device_session(token)
        row = await store.installation()
        if (
            session is None
            or row is None
            or any(
                session[key] != row[key] for key in ("vault_id", "device_id", "epoch", "generation")
            )
        ):
            raise VaultProtocolError("unauthorized")
        pins = pins_of(row)
        device_origin(origins, pins.get("origin"))
        if self._signer is None or pins["server_kid"] != self._signer.kid:
            raise VaultProtocolError("unavailable")
        return row, pins

    async def replace_recovery_authority(
        self, envelope: Any, token: bytes, origins: list[str]
    ) -> dict:
        row, pins = await self._owner(token, origins)
        current = verified_manifest(row)
        phone = b64u_decode(pins["phone_pub"], field="phone_pub")
        successor = verify_es256(envelope, pinned_public=phone, expected_type="manifest")
        digest = sha256(canonical_bytes(successor)).digest()
        if digest == row["digest"]:
            return {"state": "committed", "digest": b64u_encode(digest)}

        changed = ("recovery_public", "recovery_verify")
        if (
            any(successor[field] == current[field] for field in changed)
            or successor["vault"] != current["vault"]
            or successor["device"] != current["device"]
            or successor["epoch"] != row["epoch"]
            or successor["revision"] != row["revision"] + 1
            or successor["previous_digest"] != b64u_encode(row["digest"])
            or successor["ingress_public"] != current["ingress_public"]
        ):
            raise VaultProtocolError("conflict")
        for field in ("entries", "historical_lookups"):
            before, after = current.get(field, []), successor.get(field, [])
            if len(before) != len(after) or any(
                new["backup"] == old["backup"]
                or {key: value for key, value in new.items() if key != "backup"}
                != {key: value for key, value in old.items() if key != "backup"}
                for old, new in zip(before, after, strict=True)
            ):
                raise VaultProtocolError("bad_field")
        pins.update({field: successor[field] for field in changed})
        runtime = self._runtime
        committed = await runtime.publish_verified_manifest(
            vault_id=row["vault_id"],
            expected_epoch=row["epoch"],
            expected_generation=row["generation"],
            expected_revision=row["revision"],
            expected_digest=row["digest"],
            revision=successor["revision"],
            digest=digest,
            previous_digest=row["digest"],
            manifest=canonical_bytes(envelope),
            recovery_pins=canonical_bytes(pins),
        )
        if not committed:
            raise VaultProtocolError("stale_generation")
        return {"state": "committed", "digest": b64u_encode(digest)}

    async def request(self, data: Any, token: bytes, origins: list[str]) -> dict:
        if not isinstance(data, dict) or set(data) not in (
            {"manifest"},
            {"manifest", "grant"},
            {"manifest", "cancel"},
        ):
            raise VaultProtocolError("bad_field")
        runtime = self._runtime
        store = runtime.store
        row, pins = await self._owner(token, origins)
        phone = b64u_decode(pins["phone_pub"], field="phone_pub")
        body = verify_es256(data["manifest"], pinned_public=phone, expected_type="manifest")
        digest = sha256(canonical_bytes(body)).digest()
        if row["digest"] == digest:
            verified_manifest(row)
            return {"state": "committed", "digest": b64u_encode(digest)}
        if "cancel" in data:
            if data["cancel"] is not True or body["previous_digest"] != b64u_encode(row["digest"]):
                raise VaultProtocolError("conflict")
            async with runtime._updates:
                boot = runtime._leader
                if boot is None or runtime._stopping:
                    raise VaultProtocolError("unavailable")
                await store.cancel_rotation(row, digest, boot=boot)
                if self._pending is not None and self._pending.rotation.digest == digest:
                    self.close()
            return {"state": "discarded"}
        rotation = Rotation.verify(row, data["manifest"])
        if "grant" not in data:
            async with runtime._updates:
                boot = runtime._leader
                if boot is None or runtime._stopping:
                    raise VaultProtocolError("unavailable")
                await rotation.stage(store, boot)
                self.close()
                self._pending = Maintenance(rotation, self._signer, boot)
                return {"state": "prepared", "request": self._pending.envelope}

        pending = self._pending
        if (
            pending is None
            or pending.boot is not runtime._leader
            or pending.boot.lost.is_set()
            or pending.rotation.snapshot["generation"] != row["generation"]
            or pending.rotation.digest != digest
        ):
            raise VaultProtocolError("expired_request")
        grant = pending.authenticate(data["grant"], phone)
        self._pending = None

        self._active.add(pending)

        async def persist(boot) -> bool:
            if boot is not pending.boot:
                raise VaultProtocolError("stale_generation")
            pending.live()
            return await rotation.commit(
                store,
                boot,
                authorize=lambda writes: pending.scope(grant, writes),
                guard=pending.live,
            )

        def cleanup() -> None:
            self._active.discard(pending)
            pending.close()

        committed = await runtime._transition(
            row["vault_id"],
            row["epoch"],
            row["generation"],
            persist,
            cleanup=cleanup,
        )
        if not committed:
            raise VaultProtocolError("stale_generation")
        if not await store.manifest_committed(row["vault_id"], digest):
            return {"state": "progress", "digest": b64u_encode(digest)}
        return {"state": "committed", "digest": b64u_encode(digest)}
