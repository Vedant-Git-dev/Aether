"""Application ownership of the serving session and its current lease service."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from hmac import digest

import asyncpg
import httpx

from ..db_resilience import DatabaseUnavailable
from .errors import VaultProtocolError
from .pairing import PairingService
from .pairing import verified_manifest as verified_manifest
from .rotation_api import RotationApi
from .schema import (
    P256_PUBLIC_BYTES,
    b64u_decode,
    loads_strict,
    normalize_origin,
)
from .scope import VaultLocked
from .service import Installation, LeaseService
from .signing import RequestSigner
from .store import ServingBoot, VaultStore

STORAGE_ERRORS = (
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    DatabaseUnavailable,
    OSError,
    TimeoutError,
)
_CHECK_INTERVAL = 1.0
log = logging.getLogger("aether.vault.runtime")


async def _stop_workers(workers: tuple[asyncio.Task, ...]) -> None:
    for worker in workers:
        worker.cancel()
    for result in await asyncio.gather(*workers, return_exceptions=True):
        if isinstance(result, Exception):
            log.warning("A provider capture worker stopped unexpectedly.")


def _installation(row: asyncpg.Record) -> Installation:
    manifest = verified_manifest(row)
    pins = loads_strict(row["pins"])
    return Installation(
        row["vault_id"],
        row["device_id"],
        row["generation"],
        row["epoch"],
        row["digest"],
        pins["server_kid"],
        b64u_decode(pins["phone_pub"], field="phone_pub", length=P256_PUBLIC_BYTES),
        {(entry["cat"], entry["ver"]): entry["status"] for entry in manifest["entries"]},
        frozenset(entry["domain"] for entry in manifest.get("historical_lookups", ())),
        normalize_origin(pins.get("origin")),
    )


class VaultRuntime:
    async def _wake_installation(self, item: Installation, notices: bool) -> None:
        send = self._send_wake
        row = await self.store.installation()
        if (
            send is not None
            and row is not None
            and row["state"] == "available"
            and row["vault_id"] == item.vault_id
            and row["device_id"] == item.device_id
            and row["epoch"] == item.epoch
            and row["generation"] == item.generation
        ):
            notice = notices and row["fcm_notices"]
            device_token = row["fcm_device_token"]
            if device_token is not None:
                try:
                    await send(device_token, notice=notice, direct=True)
                    return
                except (httpx.HTTPError, ValueError):
                    if row["fcm_topic"] is None:
                        raise
            if row["fcm_topic"] is None:
                return
            if notice:
                await send(row["fcm_topic"], notice=True)
            else:
                await send(row["fcm_topic"])

    def __init__(
        self,
        store: VaultStore,
        signer: RequestSigner | None,
        *,
        pending_wait: float = 0,
        send_wake: Callable[..., Awaitable[None]] | None = None,
        leader_workers: tuple[Callable[[bytes], Awaitable[None]], ...] = (),
        ingress_identity_key: bytes | None = None,
    ) -> None:
        self.store = store
        self.pairing = PairingService(store, signer.kid if signer is not None else None)
        self.rotation = RotationApi(self, signer)
        self.pending_wait = pending_wait
        self.pending_poll = asyncio.Lock()
        self._signer = signer
        self._send_wake = send_wake
        self._leader_workers = leader_workers
        self._ingress_identity_key = ingress_identity_key
        self._service: LeaseService | None = None
        self._retiring: asyncio.Task | None = None
        self._worker: asyncio.Task | None = None
        self._leader: ServingBoot | None = None
        self._updates = asyncio.Lock()
        self._transitions: set[asyncio.Task[bool]] = set()
        self._stopping = False
        self._fenced_epoch: tuple[bytes, int] | None = None

    async def __aenter__(self) -> VaultRuntime:
        if self._signer is not None:
            self._worker = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._stopping = True
        await asyncio.gather(*self._transitions, return_exceptions=True)
        self.rotation.close()
        if self._worker is not None:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker

    @property
    def public_signer_kid(self) -> str | None:
        return self._signer.kid if self._signer is not None else None

    @property
    def public_signer_key(self) -> bytes | None:
        return self._signer.public if self._signer is not None else None

    def serving(self) -> LeaseService:
        if self._stopping or self._service is None or self._service.closed:
            raise VaultProtocolError("unavailable")
        return self._service

    async def device_service(self, token_hash: bytes, origin: str | None) -> LeaseService:
        session = await self.store.device_session(token_hash)
        if session is None:
            raise VaultProtocolError("unauthorized")
        if session["state"] == "locked":
            raise VaultProtocolError("locked")
        service = self.serving()
        item = service.installation
        if origin is not None and origin != item.origin:
            raise VaultProtocolError("unauthorized")
        if (session["vault_id"], session["device_id"], session["epoch"], session["generation"]) != (
            item.vault_id,
            item.device_id,
            item.epoch,
            item.generation,
        ):
            raise VaultProtocolError("stale_generation")
        return service

    async def apply_verified_control(
        self, *, vault_id: bytes, epoch: int, generation: int, state: str
    ) -> bool:
        """Fence local work and join its cleanup before acknowledging a verified control."""
        return await self._transition(
            vault_id,
            epoch,
            generation,
            lambda boot: self.store.set_state(
                vault_id,
                state,
                expected_epoch=epoch,
                expected_generation=generation,
                boot=boot,
            ),
            fence_epoch=state in {"locked", "revoked"},
        )

    async def apply_control(
        self,
        *,
        vault_id: bytes,
        epoch: int,
        generation: int,
        state: str,
        next_epoch: int,
        duplicate: bool = False,
    ) -> str:
        """Apply a verified control, or confirm one that already landed.

        The compare-and-swap uses the exact snapshot the device signature was
        verified against, so an enable and a lock that overlap cannot apply a
        transition to a state the owner did not sign. A duplicate is
        acknowledged only after the first request's cleanup has been joined,
        because both run under the same transition lock.
        """
        if self._stopping:
            raise VaultProtocolError("unavailable")
        if not duplicate and state in {"locked", "revoked"}:
            self.rotation.fence(vault_id, epoch)
        async with self._updates:
            boot = self._leader
            if boot is None:
                raise VaultProtocolError("unavailable")
            await boot.check()
            row = await self.store.installation()
            if row is None or bytes(row["vault_id"]) != vault_id:
                return "stale"
            if not duplicate and (row["epoch"], row["generation"]) == (epoch, generation):
                if state in {"locked", "revoked"}:
                    self._fenced_epoch = (vault_id, epoch)
                    self._start_retirement()
                try:
                    applied = await self.store.set_state(
                        vault_id,
                        state,
                        expected_epoch=epoch,
                        expected_generation=generation,
                        boot=boot,
                    )
                    return "applied" if applied else "stale"
                finally:
                    await self._retire()
            if row["epoch"] == next_epoch and row["state"] == state:
                await self._retire()
                return "confirmed"
            return "stale"

    async def restore(self, request, origins: list[str]) -> dict:
        row, replacement = await self.pairing.verify_restore(request, origins)
        installed = await self._transition(
            row["vault_id"],
            row["epoch"],
            row["generation"],
            lambda boot: self.store.replace_device(row, **replacement, boot=boot),
        )
        if not installed:
            raise VaultProtocolError("conflict")
        return await self.pairing.replacement_session(row, replacement["device_id"])

    async def publish_verified_manifest(
        self,
        *,
        vault_id: bytes,
        expected_epoch: int,
        expected_generation: int,
        expected_revision: int,
        expected_digest: bytes,
        revision: int,
        digest: bytes,
        previous_digest: bytes,
        manifest: bytes,
        recovery_pins: bytes | None = None,
    ) -> bool:
        return await self._transition(
            vault_id,
            expected_epoch,
            expected_generation,
            lambda boot: self.store.publish_manifest(
                vault_id=vault_id,
                expected_epoch=expected_epoch,
                expected_generation=expected_generation,
                expected_revision=expected_revision,
                expected_digest=expected_digest,
                revision=revision,
                digest=digest,
                previous_digest=previous_digest,
                manifest=manifest,
                boot=boot,
                recovery_pins=recovery_pins,
            ),
        )

    async def _transition(
        self,
        vault_id: bytes,
        epoch: int,
        generation: int,
        persist: Callable[[ServingBoot], Awaitable[bool]],
        *,
        fence_epoch: bool = False,
        cleanup: Callable[[], None] | None = None,
    ) -> bool:
        if self._stopping:
            if cleanup is not None:
                cleanup()
            raise VaultProtocolError("unavailable")
        service = self._service
        if fence_epoch and service is not None:
            item = service.installation
            if (item.vault_id, item.epoch, item.generation) == (vault_id, epoch, generation):
                self._fenced_epoch = (vault_id, epoch)
                self._start_retirement()
        task = asyncio.create_task(
            self._apply_transition(vault_id, epoch, generation, persist, fence_epoch)
        )
        self._transitions.add(task)
        task.add_done_callback(self._transition_done)
        if cleanup is not None:
            task.add_done_callback(lambda _: cleanup())
        return await asyncio.shield(task)

    def _transition_done(self, task: asyncio.Task[bool]) -> None:
        self._transitions.discard(task)
        if not task.cancelled():
            task.exception()

    async def _apply_transition(
        self,
        vault_id: bytes,
        epoch: int,
        generation: int,
        persist: Callable[[ServingBoot], Awaitable[bool]],
        fence_epoch: bool,
    ) -> bool:
        async with self._updates:
            boot = self._leader
            if boot is None:
                raise VaultProtocolError("unavailable")
            await boot.check()
            row = await self.store.installation()
            if row is None or (row["vault_id"], row["epoch"], row["generation"]) != (
                vault_id,
                epoch,
                generation,
            ):
                return False
            if fence_epoch:
                self._fenced_epoch = (vault_id, epoch)
            self._start_retirement()
            try:
                return await persist(boot)
            finally:
                await self._retire()

    async def _run(self) -> None:
        while True:
            try:
                async with self.store.serving_boot() as boot:
                    await boot.listen_for_panel_changes()
                    self._leader = boot
                    workers = ()
                    capture_vault = None
                    try:
                        while not boot.lost.is_set():
                            async with self._updates:
                                row = await self._refresh(boot)
                            current = self._capture_vault(row)
                            if current != capture_vault:
                                await _stop_workers(workers)
                                workers = self._start_capture(current, boot)
                                capture_vault = current
                            try:
                                await asyncio.wait_for(boot.lost.wait(), _CHECK_INTERVAL)
                            except TimeoutError:
                                continue
                    finally:
                        self._leader = None
                        self.rotation.retire_boot(boot)
                        self._start_retirement()
                        try:
                            await _stop_workers(workers)
                        finally:
                            await self._retire()
            except (VaultProtocolError, *STORAGE_ERRORS):
                pass
            await asyncio.sleep(_CHECK_INTERVAL)

    def _capture_vault(self, row: asyncpg.Record | None) -> bytes | None:
        if not self._leader_workers or row is None or row["state"] not in {"locked", "available"}:
            return None
        signer = self._signer
        assert signer is not None
        pins = loads_strict(row["pins"])
        if isinstance(pins, dict) and pins.get("server_kid") == signer.kid:
            return row["vault_id"]
        return None

    def _start_capture(self, vault_id: bytes | None, boot: ServingBoot) -> tuple[asyncio.Task, ...]:
        if vault_id is None or self._stopping or boot.lost.is_set():
            return ()
        assert self._ingress_identity_key is not None
        key = digest(self._ingress_identity_key, b"aether/ingress/v1:" + vault_id, "sha256")
        return tuple(asyncio.create_task(worker(key)) for worker in self._leader_workers)

    async def _refresh(self, boot: ServingBoot) -> asyncpg.Record | None:
        await boot.check()
        row = await self.store.installation()
        service = self._service
        if service is not None and not service.closed:
            with suppress(VaultProtocolError):
                service._require_live()
        if (
            row is None
            or row["state"] != "available"
            or (row["vault_id"], row["epoch"]) == self._fenced_epoch
            or self._stopping
        ):
            await self._retire()
        elif (
            service is None
            or service.closed
            or row["generation"] != service.installation.generation
        ):
            await self._retire()
            # A paired installation with unavailable crypto or invalid pins serves no work.
            signer = self._signer
            assert signer is not None
            with suppress(VaultLocked, ValueError, RecursionError):
                self._service = LeaseService(
                    self.store,
                    boot,
                    _installation(row),
                    signer,
                    wake=self._wake_installation if self._send_wake is not None else None,
                )
        return row

    def _start_retirement(self) -> None:
        service, self._service = self._service, None
        if service is not None:
            service.close()
            self._retiring = asyncio.create_task(service.drain())

    async def _retire(self) -> None:
        self._start_retirement()
        if self._retiring is not None:
            await asyncio.shield(self._retiring)
            self._retiring = None
