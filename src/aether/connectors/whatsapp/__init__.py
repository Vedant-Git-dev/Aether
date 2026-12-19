"""Supervise one linked device. Chat stays closed without a verified scope acknowledgment."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress

from ...config import AppConfig, WhatsAppMode
from ...config_validation import whatsapp_config_error
from ...memory.crypto import Cipher
from ..base import MessagingConnector
from .protocol import Control, Frame, Load, ProtocolError, Save, State, Status, Transport
from .store import DEVICE, Lease, RecoveryRequired, SessionStore
from .transport import PipeTransport

log = logging.getLogger("aether.connectors.whatsapp")
REQUEST_TIMEOUT = 8
PING_INTERVAL = 30
RENEW_INTERVAL = 900


class Revoked(RecoveryRequired):
    pass


class WhatsAppConnector(MessagingConnector):
    name = "whatsapp"
    chat_ready = False

    def __init__(
        self,
        config: AppConfig,
        pool,
        cipher: Cipher,
        *,
        transport: Callable[[], Transport] = PipeTransport,
    ):
        super().__init__(enabled=config.messaging.whatsapp.enabled)
        self.config = config
        self.store = SessionStore(pool, cipher)
        self.state: State = "disconnected"
        self.problem: str | None = None
        self._transport = transport
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._lease: Lease | None = None
        self._unlink = False
        self._serial = 0

    async def start(self) -> None:
        async with self._lock:
            if self._task and not self._task.done():
                return
            settings = self.config.messaging.whatsapp
            self._enabled = settings.enabled
            if not self.enabled:
                return
            self.problem = whatsapp_config_error(self.config)
            if self.problem or not settings.mode:
                return
            self._stop.clear()
            self._unlink = False
            self._task = asyncio.create_task(self._run(settings.mode))

    async def stop(self) -> None:
        async with self._lock:
            await self._shutdown()

    async def _shutdown(self):
        self._stop.set()
        if self._task:
            await asyncio.shield(self._task)
            self._task = None
        self._enabled = False
        self.state = "disconnected"

    async def disconnect(self) -> bool:
        """Fence writes first. Return whether remote logout was confirmed."""
        async with self._lock:
            generation = await self.store.revoke(self._lease.generation if self._lease else None)
            self._unlink = True
            self._logout_confirmed = False
            try:
                await self._shutdown()
            finally:
                if generation is not None:
                    await self.store.purge(generation)
            return self._logout_confirmed

    async def _wait(self, seconds: float):
        with suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), seconds)

    async def _run(self, mode: WhatsAppMode):
        delay = 1
        while not self._stop.is_set():
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    self._lease = await self.store.claim(mode)
                if self._lease is None:
                    self.state = "disconnected"
                    return
                if not self._stop.is_set():
                    await self._serve(self._lease)
                return
            except RecoveryRequired as error:
                if isinstance(error, Revoked) and self._lease:
                    try:
                        async with asyncio.timeout(REQUEST_TIMEOUT):
                            await self.store.revoke(self._lease.generation)
                            await self.store.purge(self._lease.generation)
                    except Exception:
                        log.warning("Could not clear a revoked WhatsApp session")
                self.state = "needs_pairing"
                self.problem = "Check the saved WhatsApp session or link the account again."
                return
            except (FileNotFoundError, PermissionError, ProtocolError):
                self.state = "disconnected"
                self.problem = "Install a compatible WhatsApp bridge."
                return
            except Exception:
                self.state = "reconnecting"
                self.problem = "WhatsApp is unavailable. Retrying automatically."
                log.warning("WhatsApp connection interrupted")
            finally:
                if self._lease:
                    with suppress(Exception):
                        async with asyncio.timeout(REQUEST_TIMEOUT):
                            await self.store.release(self._lease.generation)
                    self._lease = None
            await self._wait(delay)
            delay = min(900, delay * 2)

    async def _serve(self, lease: Lease):
        bridge = self._transport()
        clock = asyncio.get_running_loop().time
        renew = clock() + RENEW_INTERVAL
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                await bridge.start()
            status = await self._request(bridge, lease, "start")
            if "restore" not in status.capabilities:
                raise ProtocolError
            self.state = "verifying"
            await self._request(bridge, lease, "restore")
            self.state = "disconnected"
            self.problem = None
            while not self._stop.is_set():
                await self._wait(PING_INTERVAL)
                if self._stop.is_set():
                    break
                if clock() >= renew:
                    async with asyncio.timeout(REQUEST_TIMEOUT):
                        await self.store.renew(lease.generation)
                    renew = clock() + RENEW_INTERVAL
                await self._request(bridge, lease, "ping")
            try:
                status = await self._request(bridge, lease, "unlink" if self._unlink else "stop")
                self._logout_confirmed = self._unlink and status.error is None
            except RecoveryRequired:
                raise
            except Exception:
                log.warning("WhatsApp did not confirm shutdown")
        finally:
            await bridge.close()

    async def _request(self, bridge: Transport, lease: Lease, kind: str) -> Status:
        self._serial += 1
        binding = lease.binding
        request = Frame(
            version=1,
            id=self._serial,
            generation=lease.generation,
            permission=binding.permission,
            payload=Control(
                kind=kind, mode=binding.mode, account=binding.account, revision=lease.revision
            ),
        )
        async with asyncio.timeout(REQUEST_TIMEOUT):
            loaded = False
            for _ in range(32):
                response = await bridge.exchange(request)
                request.match(response)
                result = response.payload
                if isinstance(result, Status):
                    break
                if (
                    not isinstance(result, (Load, Save))
                    or kind in ("start", "unlink")
                    or self._unlink
                ):
                    raise ProtocolError
                if kind == "restore" and not loaded:
                    if not isinstance(result, Load) or result.key != DEVICE:
                        raise ProtocolError
                    loaded = True
                records = await self.store.keys(lease.generation, result)
                lease.revision = records.revision
                request = request.model_copy(update={"payload": records})
            else:
                raise ProtocolError
            if result.error == "revoked":
                raise Revoked
            if result.error == "invalid_session" or result.state == "needs_pairing":
                raise RecoveryRequired
            if result.error == "temporary" or result.state == "reconnecting":
                raise ConnectionError
            if kind in ("restore", "ping"):
                if kind == "restore" and not loaded:
                    raise ProtocolError
                if result.account != binding.account:
                    raise RecoveryRequired
                if result.state != "disconnected" or result.error:
                    raise ProtocolError
            elif result.state != "disconnected" or (result.error and kind != "unlink"):
                raise ProtocolError
            return result
