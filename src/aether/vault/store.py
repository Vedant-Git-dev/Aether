"""SQL for the vault's own state, credentials, queue and migration journal.

The wire format and the scoped key boundary live elsewhere. This module only
stores public protocol metadata, opaque hashes and sealed envelopes. CAS is a
single conditional UPDATE, so two writers cannot both advance the manifest.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from secrets import token_bytes
from typing import Any

import asyncpg

from ..memory.allowlist import PLAINTEXT_ALLOWLIST, SEALED_COLUMNS
from .delegate_state import cancel_credential_permits
from .errors import VaultProtocolError
from .policy import policy
from .schema import CATEGORIES, DIGEST_BYTES, ID_BYTES, MAX_SAFE_INTEGER
from .scope import ReservedWrites, VaultExhausted

_STATES = ("unpaired", "locked", "available", "revoked")
_CONTROL_FROM = {
    "locked": ["locked", "available"],
    "available": ["locked"],
    "revoked": ["locked", "available"],
}
_SESSION_KINDS = ("device", "panel")
_JOURNAL_STATES = ("pending", "done", "failed")
_SERVING_LOCK = (0x41455448, 1)
_INGRESS_LOCK = (0x41455448, 2)
_PAIR_LOCK = (0x41455448, 3)
_PANEL_CHANGE = "aether_panel_change"


def _id(value: Any, name: str) -> bytes:
    if not isinstance(value, (bytes, bytearray)) or len(value) != ID_BYTES:
        raise ValueError(f"{name} must be {ID_BYTES} bytes")
    return bytes(value)


def _digest(value: Any, name: str) -> bytes:
    if not isinstance(value, (bytes, bytearray)) or len(value) != DIGEST_BYTES:
        raise ValueError(f"{name} must be {DIGEST_BYTES} bytes")
    return bytes(value)


def _bytes(value: Any, name: str) -> bytes:
    if not isinstance(value, (bytes, bytearray)) or not value:
        raise ValueError(f"{name} must be non-empty bytes")
    return bytes(value)


class VaultStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool

    @asynccontextmanager
    async def serving_boot(self) -> AsyncIterator[ServingBoot]:
        """Hold the installation lock on one checked-out PostgreSQL session."""
        async with self._pool.acquire() as conn:
            if not await conn.fetchval("SELECT pg_try_advisory_lock($1, $2)", *_SERVING_LOCK):
                raise VaultProtocolError("unavailable")
            boot = ServingBoot(conn, self._pool)
            conn.add_termination_listener(boot._connection_lost)
            try:
                async with conn.transaction():
                    await boot.check()
                    await conn.execute(
                        "UPDATE vault_state SET generation = generation + 1, updated_at = now()"
                    )
                yield boot
            finally:
                boot.lost.set()
                # Pool release resets the session, including its advisory locks.
                # Asyncpg may already have detached the proxy on connection loss.
                with suppress(asyncpg.InterfaceError):
                    if boot.panel_changes is not None:
                        await conn.remove_listener(_PANEL_CHANGE, boot._panel_changed)
                    conn.remove_termination_listener(boot._connection_lost)

    async def create(
        self,
        *,
        vault_id: bytes,
        device_id: bytes,
        digest: bytes,
        manifest: bytes,
        pins: bytes,
        epoch: int = 1,
        revision: int = 1,
        state: str = "locked",
        previous_digest: bytes | None = None,
    ) -> None:
        vault_id = _id(vault_id, "vault_id")
        device_id = _id(device_id, "device_id")
        digest = _digest(digest, "digest")
        if previous_digest is not None:
            previous_digest = _digest(previous_digest, "previous_digest")
        if state not in _STATES:
            raise ValueError(f"unknown vault state {state!r}")
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO vault_state"
                " (vault_id, device_id, epoch, revision, digest, manifest, pins, state)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                vault_id,
                device_id,
                epoch,
                revision,
                digest,
                _bytes(manifest, "manifest"),
                _bytes(pins, "pins"),
                state,
            )
            await conn.execute(
                "INSERT INTO vault_manifest"
                " (vault_id, revision, digest, previous_digest, manifest)"
                " VALUES ($1, $2, $3, $4, $5)",
                vault_id,
                revision,
                digest,
                previous_digest,
                _bytes(manifest, "manifest"),
            )

    async def load(self, vault_id: bytes) -> asyncpg.Record | None:
        return await self._pool.fetchrow(
            "SELECT vault_id, device_id, epoch, revision, digest, manifest, pins,"
            " state, generation, updated_at FROM vault_state WHERE vault_id = $1",
            _id(vault_id, "vault_id"),
        )

    async def installation(self) -> asyncpg.Record | None:
        return await self._pool.fetchrow(
            "SELECT vault_id, device_id, epoch, revision, digest, manifest, pins, state, generation,"
            " fcm_topic, fcm_notices, fcm_device_token"
            " FROM vault_state"
        )

    async def locked_snapshot(self, snapshot, *, connection: asyncpg.Connection) -> bool:
        return bool(
            await connection.fetchval(
                "SELECT true FROM vault_state WHERE vault_id = $1 AND device_id = $2"
                " AND epoch = $3 AND digest = $4 AND generation = $5 AND state = 'locked' FOR SHARE",
                *(
                    snapshot[name]
                    for name in ("vault_id", "device_id", "epoch", "digest", "generation")
                ),
            )
        )

    @asynccontextmanager
    async def _mutation(
        self, boot: ServingBoot | None, *, check: Callable[[], None] | None = None
    ) -> AsyncIterator[asyncpg.Connection]:
        if boot is not None:
            if boot._pool is not self._pool:
                raise VaultProtocolError("stale_generation")
            async with boot.mutation(check=check) as conn:
                yield conn
        else:
            async with self._pool.acquire() as conn, conn.transaction():
                # Offline writers still arbitrate through the row CAS. Their shared
                # lock excludes a serving boot without excluding each other.
                if not await conn.fetchval(
                    "SELECT pg_try_advisory_xact_lock_shared($1, $2)", *_SERVING_LOCK
                ):
                    raise VaultProtocolError("unavailable")
                yield conn

    async def publish_manifest(
        self,
        *,
        vault_id: bytes,
        expected_revision: int,
        expected_digest: bytes,
        expected_epoch: int,
        expected_generation: int,
        revision: int,
        digest: bytes,
        previous_digest: bytes,
        manifest: bytes,
        boot: ServingBoot | None = None,
        recovery_pins: bytes | None = None,
    ) -> bool:
        """CAS the current manifest under the serving boot or offline leadership lock."""
        vault_id = _id(vault_id, "vault_id")
        expected_digest = _digest(expected_digest, "expected_digest")
        digest = _digest(digest, "digest")
        previous_digest = _digest(previous_digest, "previous_digest")
        manifest = _bytes(manifest, "manifest")
        if revision != expected_revision + 1 or previous_digest != expected_digest:
            return False
        async with self._mutation(boot) as conn:
            row = await conn.fetchrow(
                "UPDATE vault_state SET revision = $1, digest = $2, manifest = $3,"
                " pins = COALESCE($9, pins),"
                " generation = generation + 1, updated_at = now()"
                " WHERE vault_id = $4 AND revision = $5 AND digest = $6"
                " AND epoch = $7 AND generation = $8 AND state IN ('locked', 'available')"
                " RETURNING revision",
                revision,
                digest,
                manifest,
                vault_id,
                expected_revision,
                expected_digest,
                expected_epoch,
                expected_generation,
                recovery_pins,
            )
            if row is None:
                return False
            await conn.execute(
                "INSERT INTO vault_manifest"
                " (vault_id, revision, digest, previous_digest, manifest)"
                " VALUES ($1, $2, $3, $4, $5)",
                vault_id,
                revision,
                digest,
                previous_digest,
                manifest,
            )
        if boot is not None:
            boot.authorization_revision += 1
        return True

    async def set_state(
        self,
        vault_id: bytes,
        state: str,
        *,
        expected_epoch: int,
        expected_generation: int,
        boot: ServingBoot | None = None,
    ) -> bool:
        """Apply a verified control under the serving boot or offline leadership lock."""
        if state not in _CONTROL_FROM:
            raise ValueError(f"unknown control target {state!r}")
        async with self._mutation(boot) as conn:
            row = await conn.fetchrow(
                "UPDATE vault_state SET state = $1, epoch = epoch + 1,"
                " generation = generation + 1, updated_at = now(),"
                " fcm_topic = CASE WHEN $1 = 'revoked' THEN NULL ELSE fcm_topic END,"
                " fcm_device_token = CASE WHEN $1 = 'revoked' THEN NULL ELSE fcm_device_token END,"
                " fcm_notices = fcm_notices AND $1 <> 'revoked'"
                " WHERE vault_id = $2 AND epoch = $3 AND generation = $4"
                " AND state = ANY($5::text[]) RETURNING generation",
                state,
                _id(vault_id, "vault_id"),
                expected_epoch,
                expected_generation,
                _CONTROL_FROM[state],
            )
            if row is None:
                return False
            if state in {"locked", "revoked"}:
                await conn.execute(
                    "UPDATE vault_delegate SET state = 'revoking' WHERE vault_id = $1"
                    " AND state IN ('pending','active')",
                    vault_id,
                )
                await cancel_credential_permits(conn, vault_id)
                await conn.execute(
                    "UPDATE vault_job SET phase = 'cancelled', reason = 'authorization_revoked',"
                    " updated_at = clock_timestamp() WHERE vault_id = $1"
                    " AND phase IN ('waiting','claimed','running')",
                    vault_id,
                )
            if boot is not None:
                boot.authorization_revision += 1
            return True

    async def reserve_aead(
        self,
        *,
        vault_id: bytes,
        cat: str,
        ver: int,
        count: int,
        connection: asyncpg.Connection | None = None,
    ) -> ReservedWrites:
        """Reserve writes before sealing. Unused writes are burned on failure or restart."""
        vault_id = _id(vault_id, "vault_id")
        if cat not in CATEGORIES or cat == "ingress":
            raise ValueError("expected a storage key category")
        if type(ver) is not int or not 1 <= ver <= MAX_SAFE_INTEGER:
            raise ValueError("key version must be a positive safe integer")
        if type(count) is not int or count < 1:
            raise ValueError("reservation count must be positive")
        limit = policy().aes_gcm_operational_threshold
        if count > limit:
            raise VaultExhausted("the requested encryption budget exceeds the key limit")
        executor = self._pool if connection is None else connection
        balance = await executor.fetchval(
            "INSERT INTO vault_aead_budget (vault_id, category, version, reserved)"
            " VALUES ($1, $2, $3, $4)"
            " ON CONFLICT (vault_id, category, version) DO UPDATE"
            " SET reserved = vault_aead_budget.reserved + EXCLUDED.reserved"
            " WHERE vault_aead_budget.reserved <= $5::bigint - EXCLUDED.reserved"
            " RETURNING reserved",
            vault_id,
            cat,
            ver,
            count,
            limit,
        )
        if balance is None:
            raise VaultExhausted("the key's encryption budget is spent")
        return ReservedWrites(vault_id, cat, ver, count)

    # -- one-use credentials ----------------------------------------------

    async def create_ticket(
        self,
        *,
        ticket_hash: bytes,
        vault_id: bytes,
        origin: str | None = None,
        server_kid: str | None = None,
        connection: asyncpg.Connection | None = None,
    ) -> None:
        executor = self._pool if connection is None else connection
        await executor.execute(
            "INSERT INTO vault_ticket (ticket_hash, vault_id, origin, server_kid)"
            " VALUES ($1, $2, $3, $4)",
            _digest(ticket_hash, "ticket_hash"),
            _id(vault_id, "vault_id"),
            origin,
            server_kid,
        )

    async def issue_pair_ticket(
        self,
        *,
        ticket_hash: bytes,
        vault_id: bytes,
        origin: str,
        server_kid: str,
    ) -> bytes | None:
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1, $2)", *_PAIR_LOCK)
            if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM vault_state)"):
                return None
            previous = await conn.fetchval(
                "SELECT vault_id FROM vault_ticket"
                " WHERE origin = $1 AND server_kid = $2 AND consumed_at IS NULL"
                " ORDER BY created_at DESC, ticket_hash DESC LIMIT 1",
                origin,
                server_kid,
            )
            if previous is not None:
                vault_id = bytes(previous)
                await conn.execute(
                    "UPDATE vault_ticket SET consumed_at = now()"
                    " WHERE origin = $1 AND server_kid = $2 AND consumed_at IS NULL",
                    origin,
                    server_kid,
                )
            await self.create_ticket(
                ticket_hash=ticket_hash,
                vault_id=vault_id,
                origin=origin,
                server_kid=server_kid,
                connection=conn,
            )
            return vault_id

    async def pair(
        self,
        *,
        ticket_hash: bytes,
        vault_id: bytes,
        device_id: bytes,
        digest: bytes,
        manifest: bytes,
        pins: bytes,
        origin: str,
        server_kid: str,
    ) -> bool:
        """Install one genesis pairing under a single-use ticket.

        The ticket row is locked, the installation is written and the ticket is
        burned in one transaction, so two concurrent pairings cannot both win
        and a crash cannot leave a half-installed vault.
        """
        vault_id = _id(vault_id, "vault_id")
        digest = _digest(digest, "digest")
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1, $2)", *_PAIR_LOCK)
            ticket = await conn.fetchrow(
                "SELECT vault_id FROM vault_ticket"
                " WHERE ticket_hash = $1 AND consumed_at IS NULL"
                " AND vault_id = $2 AND origin = $3 AND server_kid = $4"
                " FOR UPDATE",
                _digest(ticket_hash, "ticket_hash"),
                vault_id,
                origin,
                server_kid,
            )
            if ticket is None:
                return False
            if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM vault_state)"):
                return False
            await conn.execute(
                "INSERT INTO vault_state"
                " (vault_id, device_id, epoch, revision, digest, manifest, pins, state)"
                " VALUES ($1, $2, 1, 1, $3, $4, $5, 'locked')",
                vault_id,
                _id(device_id, "device_id"),
                digest,
                _bytes(manifest, "manifest"),
                _bytes(pins, "pins"),
            )
            await conn.execute(
                "INSERT INTO vault_manifest"
                " (vault_id, revision, digest, previous_digest, manifest)"
                " VALUES ($1, 1, $2, NULL, $3)",
                vault_id,
                digest,
                _bytes(manifest, "manifest"),
            )
            await conn.execute(
                "UPDATE vault_ticket SET consumed_at = now() WHERE ticket_hash = $1",
                _digest(ticket_hash, "ticket_hash"),
            )
            return True

    async def retained_event_refs(self, vault: bytes) -> tuple[tuple[str, int], ...]:
        rows = await self._pool.fetch(
            "SELECT version FROM vault_rotation_lookup WHERE vault_id = $1 AND domain = 'event.dedup'",
            vault,
        )
        return tuple(("memory", row["version"]) for row in rows)

    async def manifest_committed(self, vault: bytes, digest: bytes) -> bool:
        return bool(
            await self._pool.fetchval(
                "SELECT 1 FROM vault_manifest WHERE vault_id = $1 AND digest = $2",
                vault,
                digest,
            )
        )

    async def cancel_rotation(
        self,
        previous: asyncpg.Record,
        digest: bytes,
        *,
        boot: ServingBoot,
    ) -> None:
        async with self._mutation(boot) as conn:
            vault = previous["vault_id"]
            if not await conn.fetchval(
                "SELECT 1 FROM vault_state WHERE vault_id = $1 AND epoch = $2 AND generation = $3"
                " AND digest = $4 FOR NO KEY UPDATE",
                vault,
                previous["epoch"],
                previous["generation"],
                previous["digest"],
            ):
                raise VaultProtocolError("stale_generation")
            await conn.execute(
                "DELETE FROM vault_rotation WHERE vault_id = $1 AND digest = $2 AND state = 'prepared'",
                vault,
                digest,
            )

    async def replace_device(
        self,
        previous: asyncpg.Record,
        *,
        challenge: bytes,
        device_id: bytes,
        digest: bytes,
        signer_id: bytes,
        retired_signer: bytes,
        manifest: bytes,
        pins: bytes,
        boot: ServingBoot,
    ) -> bool:
        vault = previous["vault_id"]
        epoch = previous["epoch"]
        revision = previous["revision"] + 1
        async with self._mutation(boot) as conn:
            updated = await conn.fetchval(
                "UPDATE vault_state SET device_id = $1, epoch = epoch + 1, revision = $2,"
                " digest = $3, manifest = $4, pins = $5, state = 'locked', fcm_topic = NULL,"
                " fcm_notices = FALSE, fcm_device_token = NULL,"
                " generation = generation + 1, updated_at = now()"
                " WHERE vault_id = $6 AND epoch = $7 AND generation = $8 AND digest = $9"
                " AND NOT EXISTS (SELECT 1 FROM vault_retired_device"
                " WHERE vault_id = $6 AND (device_id = $1 OR signer_id = $10))"
                " RETURNING generation",
                device_id,
                revision,
                digest,
                manifest,
                pins,
                vault,
                epoch,
                previous["generation"],
                previous["digest"],
                signer_id,
            )
            if updated is None:
                return False
            consumed = await conn.fetchval(
                "UPDATE vault_challenge SET consumed_at = now()"
                " WHERE challenge_hash = $1 AND consumed_at IS NULL AND expires_at > now()"
                " AND vault_id = $2 AND device_id = $3 AND purpose = 'restore' AND epoch = $4"
                " RETURNING true",
                challenge,
                vault,
                device_id,
                epoch,
            )
            if not consumed:
                raise VaultProtocolError("expired_challenge")
            await conn.execute(
                "INSERT INTO vault_manifest (vault_id, revision, digest, previous_digest, manifest)"
                " VALUES ($1, $2, $3, $4, $5)",
                vault,
                revision,
                digest,
                previous["digest"],
                manifest,
            )
            await conn.execute(
                "INSERT INTO vault_retired_device (vault_id, device_id, signer_id) VALUES ($1, $2, $3)",
                vault,
                previous["device_id"],
                retired_signer,
            )
            await conn.execute(
                "UPDATE vault_session SET revoked_at = now() WHERE vault_id = $1 AND revoked_at IS NULL",
                vault,
            )
            boot.authorization_revision += 1
            return True

    async def consume_ticket(self, ticket_hash: bytes) -> bytes | None:
        row = await self._pool.fetchrow(
            "UPDATE vault_ticket SET consumed_at = now()"
            " WHERE ticket_hash = $1 AND consumed_at IS NULL"
            " RETURNING vault_id",
            _digest(ticket_hash, "ticket_hash"),
        )
        return None if row is None else bytes(row["vault_id"])

    async def create_challenge(
        self,
        *,
        challenge_hash: bytes,
        vault_id: bytes,
        device_id: bytes,
        purpose: str,
        epoch: int,
        expires_at: Any,
    ) -> None:
        await self._pool.execute(
            "INSERT INTO vault_challenge"
            " (challenge_hash, vault_id, device_id, purpose, epoch, expires_at)"
            " VALUES ($1, $2, $3, $4, $5, $6)",
            _digest(challenge_hash, "challenge_hash"),
            _id(vault_id, "vault_id"),
            _id(device_id, "device_id"),
            purpose,
            epoch,
            expires_at,
        )

    async def consume_challenge(
        self,
        challenge_hash: bytes,
        *,
        vault_id: bytes,
        device_id: bytes,
        purpose: str,
        epoch: int,
    ) -> asyncpg.Record | None:
        # A challenge is bound to the epoch it was minted in, so a control
        # signed for an older base cannot consume a challenge minted after a
        # competing transition.
        return await self._pool.fetchrow(
            "UPDATE vault_challenge SET consumed_at = now()"
            " WHERE challenge_hash = $1 AND consumed_at IS NULL AND expires_at > now()"
            " AND vault_id = $2 AND device_id = $3 AND purpose = $4 AND epoch = $5"
            " RETURNING vault_id, device_id, purpose, epoch",
            _digest(challenge_hash, "challenge_hash"),
            _id(vault_id, "vault_id"),
            _id(device_id, "device_id"),
            purpose,
            epoch,
        )

    async def create_session(
        self,
        *,
        session_hash: bytes,
        vault_id: bytes,
        device_id: bytes | None,
        kind: str,
        epoch: int,
        expires_at: Any,
    ) -> None:
        if kind not in _SESSION_KINDS:
            raise ValueError(f"unknown session kind {kind!r}")
        await self._pool.execute(
            "INSERT INTO vault_session"
            " (session_hash, vault_id, device_id, kind, epoch, expires_at)"
            " VALUES ($1, $2, $3, $4, $5, COALESCE($6::timestamptz, 'infinity'))",
            _digest(session_hash, "session_hash"),
            _id(vault_id, "vault_id"),
            None if device_id is None else _id(device_id, "device_id"),
            kind,
            epoch,
            expires_at,
        )

    async def revoke_session(self, session_hash: bytes) -> bool:
        row = await self._pool.fetchrow(
            "UPDATE vault_session SET revoked_at = now()"
            " WHERE session_hash = $1 AND revoked_at IS NULL RETURNING session_hash",
            _digest(session_hash, "session_hash"),
        )
        return row is not None

    async def register_fcm(
        self,
        session_hash: bytes,
        snapshot: Any,
        challenge: bytes,
        target: str,
        *,
        notices: bool = False,
        direct: bool = False,
    ) -> None:
        vault, device, epoch, generation = (
            snapshot[key] for key in ("vault_id", "device_id", "epoch", "generation")
        )
        async with self._pool.acquire() as conn, conn.transaction():
            if not await conn.fetchval(
                "SELECT 1 FROM vault_state WHERE vault_id = $1 AND device_id = $2"
                " AND epoch = $3 AND generation = $4 FOR UPDATE",
                vault,
                device,
                epoch,
                generation,
            ):
                raise VaultProtocolError("stale_generation")
            store = VaultStore(conn)
            if await store.active_session(session_hash, "device", for_delivery=True) is None:
                raise VaultProtocolError("unauthorized")
            if (
                await store.consume_challenge(
                    challenge,
                    vault_id=vault,
                    device_id=device,
                    epoch=epoch,
                    purpose="push_registration",
                )
                is None
            ):
                raise VaultProtocolError("expired_challenge")
            await conn.execute(
                "UPDATE vault_state SET"
                " fcm_topic = CASE WHEN $4 THEN fcm_topic ELSE $2 END,"
                " fcm_device_token = CASE WHEN $4 THEN $2 ELSE NULL END,"
                " fcm_notices = $3 WHERE vault_id = $1",
                vault,
                target,
                notices,
                direct,
            )

    async def device_session(self, session_hash: bytes) -> asyncpg.Record | None:
        return await self.active_session(session_hash, "device")

    async def session_was_locked(self, session_hash: bytes) -> bool:
        return bool(
            await self._pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM vault_session s JOIN vault_state v"
                " ON v.vault_id = s.vault_id AND v.device_id = s.device_id"
                " WHERE s.session_hash = $1 AND s.revoked_at IS NULL"
                " AND s.expires_at > clock_timestamp() AND v.state = 'locked'"
                " AND s.epoch = v.epoch - 1)",
                _digest(session_hash, "session_hash"),
            )
        )

    async def active_session(
        self, session_hash: bytes, kind: str, *, for_delivery: bool = False
    ) -> asyncpg.Record | None:
        # Hold the session row through delivery so a concurrent revocation
        # cannot commit between the final authorization check and the send.
        lock = " FOR SHARE OF s" if for_delivery else ""
        return await self._pool.fetchrow(
            "SELECT v.vault_id, v.device_id, v.epoch, v.generation, v.state"
            " FROM vault_session s JOIN vault_state v ON v.vault_id = s.vault_id"
            " AND v.device_id = s.device_id AND v.epoch = s.epoch"
            " WHERE s.session_hash = $1 AND s.kind = $2 AND s.revoked_at IS NULL"
            " AND s.expires_at > clock_timestamp() AND v.state IN ('locked', 'available')" + lock,
            _digest(session_hash, "session_hash"),
            kind,
        )

    # -- panel consent and socket tickets ----------------------------------

    async def create_panel_intent(
        self,
        *,
        intent_hash: bytes,
        vault_id: bytes,
        epoch: int,
        challenge_hash: bytes,
        expires_at: Any,
    ) -> None:
        await self._pool.execute(
            "INSERT INTO vault_panel_intent"
            " (intent_hash, vault_id, epoch, challenge_hash, expires_at)"
            " VALUES ($1, $2, $3, $4, $5)",
            _digest(intent_hash, "intent_hash"),
            _id(vault_id, "vault_id"),
            epoch,
            _digest(challenge_hash, "challenge_hash"),
            expires_at,
        )

    async def consent_panel_intent(
        self, *, intent_hash: bytes, challenge_hash: bytes, vault_id: bytes, epoch: int
    ) -> bool:
        row = await self._pool.fetchrow(
            "UPDATE vault_panel_intent SET state = 'consented', updated_at = now()"
            " WHERE intent_hash = $1 AND vault_id = $2 AND epoch = $3"
            " AND challenge_hash = $4 AND state = 'pending' AND expires_at > now()"
            " RETURNING state",
            _digest(intent_hash, "intent_hash"),
            _id(vault_id, "vault_id"),
            epoch,
            _digest(challenge_hash, "challenge_hash"),
        )
        return row is not None

    async def consume_panel_intent(
        self, *, intent_hash: bytes, challenge_hash: bytes, vault_id: bytes, epoch: int
    ) -> bool:
        row = await self._pool.fetchrow(
            "UPDATE vault_panel_intent SET state = 'consumed', updated_at = now()"
            " WHERE intent_hash = $1 AND vault_id = $2 AND epoch = $3"
            " AND challenge_hash = $4 AND state = 'consented' AND expires_at > now()"
            " RETURNING state",
            _digest(intent_hash, "intent_hash"),
            _id(vault_id, "vault_id"),
            epoch,
            _digest(challenge_hash, "challenge_hash"),
        )
        return row is not None

    async def create_ws_ticket(
        self,
        *,
        ticket_hash: bytes,
        session_hash: bytes,
        vault_id: bytes,
        epoch: int,
        origin: str,
        expires_at: Any,
    ) -> None:
        await self._pool.execute(
            "INSERT INTO vault_ws_ticket"
            " (ticket_hash, session_hash, vault_id, epoch, origin, expires_at)"
            " VALUES ($1, $2, $3, $4, $5, $6)",
            _digest(ticket_hash, "ticket_hash"),
            _digest(session_hash, "session_hash"),
            _id(vault_id, "vault_id"),
            epoch,
            origin,
            expires_at,
        )

    async def consume_ws_ticket(self, ticket_hash: bytes) -> asyncpg.Record | None:
        return await self._pool.fetchrow(
            "UPDATE vault_ws_ticket SET consumed_at = now()"
            " WHERE ticket_hash = $1 AND consumed_at IS NULL AND expires_at > now()"
            " RETURNING session_hash, vault_id, epoch, origin",
            _digest(ticket_hash, "ticket_hash"),
        )

    # -- ingress queue -----------------------------------------------------

    @staticmethod
    async def lock_ingress_admission(conn: asyncpg.Connection) -> None:
        await conn.execute("SELECT pg_advisory_xact_lock($1, $2)", *_INGRESS_LOCK)

    @asynccontextmanager
    async def accepting(self) -> AsyncIterator[asyncpg.Connection]:
        async with self._pool.acquire() as conn, conn.transaction():
            await self.lock_ingress_admission(conn)
            yield conn

    @staticmethod
    async def lock_ingress_installation(conn: asyncpg.Connection, vault: bytes) -> bool:
        return bool(
            await conn.fetchval("SELECT 1 FROM vault_state WHERE vault_id = $1 FOR SHARE", vault)
        )

    @staticmethod
    async def ingress_installation(conn: asyncpg.Connection) -> asyncpg.Record | None:
        return await conn.fetchrow(
            "SELECT * FROM vault_state WHERE state IN ('locked', 'available') LIMIT 1"
        )

    @staticmethod
    async def ingress_manifest_is_current(
        conn: asyncpg.Connection, vault: bytes, digest: bytes
    ) -> bool:
        return bool(
            await conn.fetchval(
                "SELECT 1 FROM vault_state WHERE vault_id = $1 AND digest = $2"
                " AND state IN ('locked', 'available') FOR SHARE",
                vault,
                digest,
            )
        )

    @staticmethod
    async def ingress_receipt(conn: asyncpg.Connection, vault: bytes, token: bytes) -> bytes | None:
        return await conn.fetchval(
            "SELECT queue_id FROM vault_ingress_receipt WHERE vault_id = $1 AND receipt_token = $2",
            vault,
            token,
        )

    async def has_ingress_receipt(self, token: bytes) -> bool:
        return bool(
            await self._pool.fetchval(
                "SELECT 1 FROM vault_ingress_receipt r JOIN vault_state v USING (vault_id)"
                " WHERE r.receipt_token = $1 AND v.state IN ('locked', 'available')",
                token,
            )
        )

    @staticmethod
    async def ingress_bytes(conn: asyncpg.Connection, vault: bytes) -> int:
        return await conn.fetchval(
            "SELECT COALESCE(sum(stored_bytes), 0)::bigint FROM vault_ingress_receipt"
            " WHERE vault_id = $1 AND state <> 'drained'",
            vault,
        )

    @staticmethod
    async def reserve_ingress(
        conn: asyncpg.Connection, vault: bytes, queue: bytes, version: int
    ) -> None:
        await conn.execute(
            "INSERT INTO vault_ingress_queue (queue_id, vault_id, ingress_ver) VALUES ($1, $2, $3)",
            queue,
            vault,
            version,
        )

    @staticmethod
    async def write_ingress_part(
        conn: asyncpg.Connection, queue: bytes, part: int, kind: str, ciphertext: bytes
    ) -> None:
        await conn.execute(
            "INSERT INTO vault_ingress_part (queue_id, part, kind, ciphertext_enc)"
            " VALUES ($1, $2, $3, $4)",
            queue,
            part,
            kind,
            ciphertext,
        )

    @staticmethod
    async def complete_ingress(
        conn: asyncpg.Connection,
        vault: bytes,
        token: bytes,
        queue: bytes,
        size: int,
        conversation: bytes | None = None,
    ) -> None:
        await conn.execute(
            "UPDATE vault_ingress_queue SET complete = TRUE, updated_at = now() WHERE queue_id = $1",
            queue,
        )
        await conn.execute(
            "INSERT INTO vault_ingress_receipt (vault_id, receipt_token, queue_id, stored_bytes, state, conversation_token)"
            " VALUES ($1, $2, $3, $4, 'queued', $5)",
            vault,
            token,
            queue,
            size,
            conversation,
        )

    _READY_INGRESS = """
        WITH pending AS (
            SELECT r.* FROM vault_ingress_receipt r
            LEFT JOIN vault_job j ON j.vault_id = r.vault_id AND j.job_id = r.queue_id
            JOIN vault_state v ON v.vault_id = r.vault_id
            WHERE r.vault_id = $1 AND r.state = 'queued' AND (j.job_id IS NULL OR
                (j.epoch = v.epoch AND j.manifest_digest = v.digest
                AND j.phase NOT IN ('cancelled','complete','review')))
        ), heads AS (
            SELECT p.* FROM pending p
            WHERE NOT EXISTS (
                SELECT 1 FROM pending older WHERE older.arrival < p.arrival AND (
                    p.conversation_token = older.conversation_token
                    OR older.conversation_token IS NULL OR p.conversation_token IS NULL
                )
            )
        )
    """

    @staticmethod
    async def next_ingress(conn: asyncpg.Connection, vault: bytes, queue: bytes):
        return await conn.fetchrow(
            VaultStore._READY_INGRESS
            + """SELECT r.queue_id, q.ingress_ver, q.complete, q.created_at
            FROM heads h JOIN vault_ingress_receipt r USING (queue_id)
            LEFT JOIN vault_ingress_queue q USING (queue_id)
            WHERE r.queue_id = $2 AND r.state = 'queued' FOR UPDATE OF r""",
            vault,
            queue,
        )

    async def ingress_heads(self, vault: bytes, limit: int, exclude=()):
        return await self._pool.fetch(
            self._READY_INGRESS
            + """SELECT h.queue_id, h.receipt_token, h.conversation_token, q.ingress_ver,
                coalesce(j.checkpoint, 0) AS checkpoint,
                EXISTS(SELECT 1 FROM vault_ingress_part p WHERE p.queue_id = h.queue_id
                    AND p.kind = 'chunk') AS has_media
            FROM heads h LEFT JOIN vault_ingress_queue q USING (queue_id)
            LEFT JOIN vault_job j ON j.vault_id = h.vault_id AND j.job_id = h.queue_id
            WHERE h.queue_id <> ALL($3::bytea[]) ORDER BY h.arrival LIMIT $2""",
            vault,
            limit,
            list(exclude),
        )

    async def claim_ingress_notice(self, receipt: bytes, conversation: bytes):
        return await self._pool.fetchrow(
            "INSERT INTO vault_ingress_notice (vault_id, epoch, conversation_token, queue_id, state)"
            " SELECT v.vault_id, v.epoch, $2, r.queue_id, 'unconfirmed'"
            " FROM vault_ingress_receipt r JOIN vault_state v USING (vault_id)"
            " WHERE r.queue_id = $1 AND v.state = 'locked'"
            " ON CONFLICT DO NOTHING RETURNING vault_id, epoch",
            receipt,
            conversation,
        )

    @asynccontextmanager
    async def sending_ingress_notice(self, vault: bytes, epoch: int, conversation: bytes):
        async with self._pool.acquire() as conn, conn.transaction():
            admitted = await conn.fetchval(
                "SELECT 1 FROM vault_state"
                " WHERE vault_id = $1 AND epoch = $2 AND state = 'locked' FOR SHARE",
                vault,
                epoch,
            )
            yield bool(admitted)
            if admitted:
                await conn.execute(
                    "UPDATE vault_ingress_notice SET state = 'sent'"
                    " WHERE vault_id = $1 AND epoch = $2 AND conversation_token = $3",
                    vault,
                    epoch,
                    conversation,
                )

    @staticmethod
    async def ingress_pending(conn: asyncpg.Connection, vault: bytes, queue: bytes) -> bool:
        return bool(
            await conn.fetchval(
                "SELECT 1 FROM vault_ingress_receipt"
                " WHERE vault_id = $1 AND queue_id = $2 AND state = 'queued'",
                vault,
                queue,
            )
        )

    @staticmethod
    async def ingress_part(
        conn: asyncpg.Connection, queue: bytes, part: int
    ) -> asyncpg.Record | None:
        return await conn.fetchrow(
            "SELECT kind, ciphertext_enc FROM vault_ingress_part WHERE queue_id = $1 AND part = $2",
            queue,
            part,
        )

    @staticmethod
    async def ingress_part_count(conn: asyncpg.Connection, queue: bytes) -> int:
        return await conn.fetchval(
            "SELECT count(*) FROM vault_ingress_part WHERE queue_id = $1", queue
        )

    @staticmethod
    async def settle_ingress(conn: asyncpg.Connection, queue: bytes, *, poison: bool) -> None:
        if not poison:
            await conn.execute("DELETE FROM vault_ingress_queue WHERE queue_id = $1", queue)
        await conn.execute(
            "UPDATE vault_ingress_receipt SET state = $2 WHERE queue_id = $1",
            queue,
            "quarantined" if poison else "drained",
        )

    async def prune_waiting_ingress(self) -> int:
        async with self.accepting() as conn:
            rows = await conn.fetch(
                "SELECT j.vault_id, j.job_id, j.phase, j.checkpoint FROM vault_job j"
                " JOIN vault_ingress_queue q ON q.vault_id = j.vault_id AND q.queue_id = j.job_id"
                " WHERE j.phase = 'cancelled' OR (j.phase IN ('waiting','complete','review')"
                " AND q.created_at <= clock_timestamp() - interval '7 days')"
                " ORDER BY q.created_at LIMIT 32 FOR UPDATE OF j SKIP LOCKED"
            )
            for row in rows:
                if row["phase"] == "waiting":
                    await conn.execute(
                        "UPDATE vault_job SET phase = $3, reason = $4, updated_at = clock_timestamp()"
                        " WHERE vault_id = $1 AND job_id = $2",
                        row["vault_id"],
                        row["job_id"],
                        "review" if row["checkpoint"] >= 2 else "cancelled",
                        "delivery_unconfirmed" if row["checkpoint"] >= 2 else "retention_expired",
                    )
                await self.settle_ingress(conn, row["job_id"], poison=False)
            return len(rows)

    async def reserve_queue(self, *, queue_id: bytes, vault_id: bytes, ingress_ver: int) -> None:
        await self._pool.execute(
            "INSERT INTO vault_ingress_queue (queue_id, vault_id, ingress_ver) VALUES ($1, $2, $3)",
            _id(queue_id, "queue_id"),
            _id(vault_id, "vault_id"),
            ingress_ver,
        )

    async def seal_queue(self, queue_id: bytes, ciphertext: bytes) -> bool:
        queue_id = _id(queue_id, "queue_id")
        ciphertext = _bytes(ciphertext, "ciphertext")
        async with self._pool.acquire() as conn, conn.transaction():
            if not await self._lock_open_queue(conn, queue_id):
                return False
            if await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM vault_ingress_part WHERE queue_id = $1)", queue_id
            ):
                return False
            await conn.execute(
                "UPDATE vault_ingress_queue SET ciphertext_enc = $1, complete = TRUE,"
                " updated_at = now() WHERE queue_id = $2",
                ciphertext,
                queue_id,
            )
            return True

    @staticmethod
    async def _lock_open_queue(conn: asyncpg.Connection, queue_id: bytes) -> bool:
        return bool(
            await conn.fetchval(
                "SELECT NOT complete FROM vault_ingress_queue WHERE queue_id = $1 FOR UPDATE",
                queue_id,
            )
        )

    async def append_part(
        self, *, queue_id: bytes, part: int, kind: str, ciphertext: bytes
    ) -> bool:
        if part < 0:
            raise ValueError("part must be non-negative")
        if kind not in ("chunk", "end"):
            raise ValueError(f"unknown part kind {kind!r}")
        queue_id = _id(queue_id, "queue_id")
        ciphertext = _bytes(ciphertext, "ciphertext")
        async with self._pool.acquire() as conn, conn.transaction():
            if not await self._lock_open_queue(conn, queue_id):
                return False
            next_part = await conn.fetchval(
                "SELECT COALESCE(MAX(part)::bigint + 1, 0)"
                " FROM vault_ingress_part WHERE queue_id = $1",
                queue_id,
            )
            if part != next_part:
                return False
            await conn.execute(
                "INSERT INTO vault_ingress_part (queue_id, part, kind, ciphertext_enc)"
                " VALUES ($1, $2, $3, $4)",
                queue_id,
                part,
                kind,
                ciphertext,
            )
            if kind == "end":
                await conn.execute(
                    "UPDATE vault_ingress_queue SET complete = TRUE, updated_at = now()"
                    " WHERE queue_id = $1",
                    queue_id,
                )
            return True

    async def queue_group(
        self, queue_id: bytes
    ) -> tuple[asyncpg.Record | None, list[asyncpg.Record]]:
        queue_id = _id(queue_id, "queue_id")
        async with self._pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
            row = await conn.fetchrow(
                "SELECT queue_id, vault_id, ingress_ver, ciphertext_enc AS ciphertext, complete, created_at"
                " FROM vault_ingress_queue WHERE queue_id = $1",
                queue_id,
            )
            parts = await conn.fetch(
                "SELECT part, kind, ciphertext_enc AS ciphertext FROM vault_ingress_part"
                " WHERE queue_id = $1 ORDER BY part",
                queue_id,
            )
        return row, list(parts)

    # -- migration journal -------------------------------------------------

    async def journal(
        self,
        *,
        job_id: bytes,
        vault_id: bytes,
        table_name: str,
        stable_id: bytes,
        state: str,
        detail_enc: bytes | None = None,
        connection: asyncpg.Connection | None = None,
    ) -> None:
        if state not in _JOURNAL_STATES:
            raise ValueError(f"unknown journal state {state!r}")
        if table_name not in SEALED_COLUMNS and table_name not in PLAINTEXT_ALLOWLIST:
            raise ValueError("unknown journal table")
        executor = self._pool if connection is None else connection
        await executor.execute(
            "INSERT INTO vault_migration_journal"
            " (job_id, vault_id, table_name, stable_id, state, detail_enc)"
            " VALUES ($1, $2, $3, $4, $5, $6)"
            " ON CONFLICT (vault_id, job_id, table_name, stable_id) DO UPDATE"
            " SET state = EXCLUDED.state, detail_enc = EXCLUDED.detail_enc,"
            " updated_at = now()",
            _id(job_id, "job_id"),
            _id(vault_id, "vault_id"),
            table_name,
            _digest(stable_id, "stable_id"),
            state,
            detail_enc,
        )

    async def journal_entry(
        self,
        *,
        vault_id: bytes,
        job_id: bytes,
        table_name: str,
        stable_id: bytes,
        connection: asyncpg.Connection | None = None,
    ) -> asyncpg.Record | None:
        executor = self._pool if connection is None else connection
        return await executor.fetchrow(
            "SELECT job_id, vault_id, table_name, stable_id, state, detail_enc, updated_at"
            " FROM vault_migration_journal"
            " WHERE vault_id = $1 AND job_id = $2 AND table_name = $3 AND stable_id = $4",
            _id(vault_id, "vault_id"),
            _id(job_id, "job_id"),
            table_name,
            _digest(stable_id, "stable_id"),
        )


class ServingBoot:
    """Revocable session ownership for one serving boot."""

    def __init__(self, connection: asyncpg.Connection, pool: asyncpg.Pool) -> None:
        self._connection = connection
        self._pool = pool
        self.identity = token_bytes(16)
        self._checks = asyncio.Lock()
        self.lost = asyncio.Event()
        self.publication = asyncio.Lock()
        self.authorization_revision = 0
        self.panel_changes: dict[str, int] | None = None

    async def listen_for_panel_changes(self) -> None:
        self.panel_changes = {}
        await self._connection.add_listener(_PANEL_CHANGE, self._panel_changed)

    def _panel_changed(self, _connection, _pid: int, _channel: str, group: str) -> None:
        if self.panel_changes is not None and group in {
            "config",
            "personality",
            "workspace",
            "events",
            "memory",
            "people",
            "tasks",
            "alerts",
            "audit",
            "traces",
            "providers",
        }:
            self.panel_changes[group] = self.panel_changes.get(group, 0) + 1

    def _connection_lost(self, _connection: asyncpg.Connection) -> None:
        self.lost.set()

    async def check(self) -> None:
        """Confirm the lock is still held by this session, including through poolers."""
        async with self._checks:
            await self._check_lock()

    async def _check_lock(self) -> None:
        if self.lost.is_set():
            raise VaultProtocolError("stale_generation")
        try:
            held = await self._connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
                " AND pid = pg_backend_pid() AND classid = $1::oid AND objid = $2::oid"
                " AND objsubid = 2 AND mode = 'ExclusiveLock' AND granted)",
                *_SERVING_LOCK,
                timeout=2.0,
            )
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
            self.lost.set()
            raise VaultProtocolError("stale_generation") from None
        if not held or self.lost.is_set():
            self.lost.set()
            raise VaultProtocolError("stale_generation")

    @asynccontextmanager
    async def mutation(
        self, *, check: Callable[[], None] | None = None
    ) -> AsyncIterator[asyncpg.Connection]:
        async with self.publication:
            await self.check()
            async with self._pool.acquire() as conn, conn.transaction():
                yield conn
                await self.check()
                if check is not None:
                    check()

    @asynccontextmanager
    async def transaction(
        self,
        *,
        vault_id: bytes,
        generation: int,
        epoch: int,
        manifest_digest: bytes,
        check: Callable[[], None] | None = None,
        delegation: tuple[bytes, int] | None = None,
        credential_permit: bytes | None = None,
    ) -> AsyncIterator[asyncpg.Connection]:
        """Fence effects against takeover, an epoch change or a new manifest."""
        await self.check()
        async with self._pool.acquire() as conn, conn.transaction():
            current = await conn.fetchval(
                "SELECT generation FROM vault_state WHERE vault_id = $1 AND generation = $2"
                " AND epoch = $3 AND digest = $4 AND state = 'available' FOR SHARE",
                vault_id,
                generation,
                epoch,
                manifest_digest,
            )
            if current is None:
                raise VaultProtocolError("stale_generation")
            expires = None
            if credential_permit is not None:
                expires = await conn.fetchval(
                    "SELECT expires FROM vault_credential_permit WHERE vault_id = $1 AND permit_id = $2"
                    " AND epoch = $3 AND manifest_digest = $4 AND state IN ('active','complete') FOR UPDATE",
                    vault_id,
                    credential_permit,
                    epoch,
                    manifest_digest,
                )
            if delegation is not None:
                grant_id, sequence = delegation
                expires = await conn.fetchval(
                    "SELECT expires_at FROM vault_delegate WHERE vault_id = $1 AND grant_id = $2"
                    " AND sequence = $3 AND epoch = $4 AND manifest_digest = $5"
                    " AND state = 'active' FOR SHARE",
                    vault_id,
                    grant_id,
                    sequence,
                    epoch,
                    manifest_digest,
                )
            if delegation is not None or credential_permit is not None:
                if expires is None:
                    raise VaultProtocolError("stale_generation")
                if not await conn.fetchval(
                    "SELECT $1 > extract(epoch FROM clock_timestamp())", float(expires)
                ):
                    raise VaultProtocolError("authorization_expired")
            yield conn
            await self.check()
            if expires is not None and not await conn.fetchval(
                "SELECT $1 > extract(epoch FROM clock_timestamp())", float(expires)
            ):
                raise VaultProtocolError("authorization_expired")
            if check is not None:
                check()


def queue_is_complete(row: asyncpg.Record | None, parts: list[asyncpg.Record]) -> bool:
    """Check the stored shape. Ingress still authenticates the encrypted content."""
    if row is None or not row["complete"]:
        return False
    if not parts:
        return bool(row["ciphertext"])
    return not row["ciphertext"] and all(
        part["part"] == index
        and part["ciphertext"]
        and part["kind"] == ("end" if index == len(parts) - 1 else "chunk")
        for index, part in enumerate(parts)
    )
