"""Supervise one linked device. Chat stays closed without a verified scope acknowledgment."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from contextlib import suppress

from ...config import AppConfig, WhatsAppMode
from ...config_validation import whatsapp_config_error
from ...memory.crypto import Cipher
from ...whatsapp_identity import direct, number, phone
from .access import Access, group_key, group_title, rules, snapshot, verified
from .owner import OwnerChat
from .pairing import PairError, Pairing, masked
from .protocol import (
    Control,
    Directory,
    Frame,
    Load,
    Lookup,
    ProtocolError,
    Save,
    State,
    Status,
    Transport,
)
from .store import DEVICE, Lease, RecoveryRequired, SessionInUse, SessionStore
from .transport import PipeTransport, installed

log = logging.getLogger("aether.connectors.whatsapp")
REQUEST_TIMEOUT = 8
PING_INTERVAL = 30
MAX_RETRY_DELAY = 30
RENEW_INTERVAL = 900


class Revoked(RecoveryRequired):
    pass


class WhatsAppConnector(OwnerChat):
    name = "whatsapp"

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
        self.pairing_available = transport is not PipeTransport or installed()
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._initialized = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._lease: Lease | None = None
        self._unlink = False
        self._serial = 0
        self.pairing = Pairing(self)
        self._io = asyncio.Lock()
        self._bridge = None
        self.access = None
        self.directory = None
        self._epoch = 0
        self.sync = None
        self.delivery = None
        self.failed = asyncio.Event()
        self._can_sync = False
        self._can_list_contacts = False

    def attach_memory(self, events, media, processor=None, owner=None, *, budget=None):
        from .sync import Sync

        self.sync = Sync(self, events, media, processor, owner or self.receive_owner, budget=budget)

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
            self._initialized.clear()
            self._stop.clear()
            self._unlink = False
            self._task = asyncio.create_task(self._run(settings.mode))

    async def resume_link(self):
        await self.start()
        with suppress(TimeoutError):
            await asyncio.wait_for(self._initialized.wait(), REQUEST_TIMEOUT)

    async def stop(self) -> None:
        async with self._lock:
            await self._shutdown()

    def invalidate(self, *, outage=False):
        if self.sync:
            self.sync.stop(outage=outage)
        self._epoch += 1
        if self.access:
            self.access.active = False
            self.access = None

    async def _shutdown(self):
        if self.delivery:
            await self.delivery.stop()
            if not self.config.messaging.whatsapp.enabled:
                await self.delivery.disable()
        self.invalidate()
        async with self.pairing.lock:
            await self.pairing.clear()
        self._stop.set()
        if self._task:
            await asyncio.shield(self._task)
            self._task = None
        self._enabled = False
        self.state = "disconnected"

    async def disconnect(self) -> bool:
        """Fence writes first. Return whether remote logout was confirmed."""
        async with self._lock:
            self.invalidate()
            generation = await self.store.revoke(self._lease.generation if self._lease else None)
            if self.delivery:
                await self.delivery.drain_canceled()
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
        self._retry_delay = 1
        while not self._stop.is_set():
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    self._lease = await self.store.claim(mode)
                if self._lease is None:
                    self.invalidate()
                    self.state = "disconnected"
                    return
                if not self._stop.is_set():
                    await self._serve(self._lease)
                return
            except SessionInUse:
                self.state = "reconnecting"
                self.problem = "Waiting for the previous WhatsApp connection to close."
                if self._retry_delay == 1:
                    log.info(self.problem)
            except RecoveryRequired as error:
                self.invalidate()
                if isinstance(error, Revoked) and self._lease:
                    try:
                        async with asyncio.timeout(REQUEST_TIMEOUT):
                            await self.store.revoke(self._lease.generation)
                            if self.delivery:
                                self.delivery.wake.set()
                            await self.store.purge(self._lease.generation)
                    except Exception:
                        log.warning("Could not clear a revoked WhatsApp session")
                self.state = "needs_pairing"
                self.problem = "Check the saved WhatsApp session or link the account again."
                return
            except (FileNotFoundError, PermissionError, ProtocolError):
                self.invalidate()
                self.state = "disconnected"
                self.problem = "Install a compatible WhatsApp bridge."
                return
            except Exception:
                self.state = "reconnecting"
                self.problem = "WhatsApp is unavailable. Retrying automatically."
                log.warning("WhatsApp connection interrupted")
            finally:
                self._initialized.set()
                if self._lease:
                    with suppress(Exception):
                        async with asyncio.timeout(REQUEST_TIMEOUT):
                            await self.store.release(self._lease.generation)
                    self._lease = None
            await self._wait(self._retry_delay)
            self._retry_delay = min(MAX_RETRY_DELAY, self._retry_delay * 2)

    async def _serve(self, lease: Lease):
        self.failed.clear()
        bridge = self._transport()
        clock = asyncio.get_running_loop().time
        renew = clock() + RENEW_INTERVAL
        try:
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    await bridge.start()
                status = await self._request(bridge, lease, "start")
            except (asyncio.IncompleteReadError, OSError) as exc:
                if isinstance(bridge, PipeTransport):
                    raise ProtocolError from exc
                raise
            if "restore" not in status.capabilities:
                raise ProtocolError
            self.state = "verifying"
            await self._request(bridge, lease, "restore")
            self._can_sync = "chat" in status.capabilities
            self._can_list_contacts = "contacts" in status.capabilities
            if "scope" in status.capabilities:
                self._bridge = bridge
                if lease.binding.confirmed:
                    await self.refresh_scope(restoring=True)
            self.state = "syncing" if self.access and self._can_sync else "disconnected"
            self.problem = None
            self._initialized.set()
            while not self._stop.is_set():
                async with asyncio.TaskGroup() as group:
                    tasks = [group.create_task(event.wait()) for event in (self.failed, self._stop)]
                    await asyncio.wait(
                        tasks, timeout=PING_INTERVAL, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in tasks:
                        task.cancel()
                if self.failed.is_set():
                    raise ConnectionError
                if self._stop.is_set():
                    break
                if clock() >= renew:
                    async with asyncio.timeout(REQUEST_TIMEOUT):
                        await self.store.renew(lease.generation)
                    renew = clock() + RENEW_INTERVAL
                await self._request(bridge, lease, "ping")
                self._retry_delay = 1
            try:
                status = await self._request(bridge, lease, "unlink" if self._unlink else "stop")
                self._logout_confirmed = self._unlink and status.error is None
            except RecoveryRequired:
                raise
            except Exception:
                log.warning("WhatsApp did not confirm shutdown")
        finally:
            self.invalidate(outage=not self._stop.is_set())
            if self.sync:
                await asyncio.gather(
                    *(t for t in (self.sync.worker, self.sync.media_worker) if t),
                    return_exceptions=True,
                )
            self._bridge = self.directory = None
            await bridge.close()

    def summary(self):
        binding = self._lease.binding if self._lease else None
        return {
            "generation": self._lease.generation if binding else None,
            "account": masked(binding.account) if binding else None,
            "mode": binding.mode if binding else None,
            "state": self.state,
            "pairing_available": self.pairing_available,
            "ready": self.chat_ready,
            "scope_ready": self.access is not None,
            "confirm_scope": bool(binding and not binding.confirmed),
            "problem": self.problem
            or (
                "The WhatsApp bridge is missing. Reinstall Aether to connect."
                if not self.pairing_available
                else None
            ),
            "progress": self.sync.status if self.sync else None,
        }

    async def _exchange(self, payload, lease, permission):
        self._serial += 1
        request = Frame(
            version=1,
            id=self._serial,
            generation=lease.generation,
            permission=permission,
            payload=payload,
        )
        async with asyncio.timeout(REQUEST_TIMEOUT):
            response = await self._bridge.exchange(request)
        request.match(response)
        if self._lease is not lease or self._stop.is_set():
            raise ProtocolError
        return response.payload

    async def _lookup(self, lease, *, include_people=True):
        entries = (
            rules(self.config.contacts)
            if include_people and lease.binding.mode == "personal"
            else set()
        )
        numbers = {phone(h) or number(h) for h in entries} - {""}
        binding = lease.binding
        if binding.mode == "dedicated" and number(binding.owner):
            numbers.add(number(binding.owner))
        data = await self._exchange(
            Lookup(
                account=binding.account,
                numbers=sorted(numbers),
                handles=sorted(h for h in entries if direct(h) and h.endswith("@lid")),
                groups=True,
            ),
            lease,
            binding.permission,
        )
        if not isinstance(data, Directory) or data.account != binding.account:
            raise ProtocolError
        return data

    async def verify_handle(self, handle):
        async with self._io:
            lease = self._lease
            if not lease or not self._bridge or lease.binding.mode != "personal":
                raise PairError("Link a personal account first.")
            tel = phone(handle)
            result = await self._exchange(
                Lookup(
                    account=lease.binding.account,
                    numbers=[tel] if tel else [],
                    groups=False,
                    handles=[] if tel else [handle],
                ),
                lease,
                lease.binding.permission,
            )
            if (
                not isinstance(result, Directory)
                or result.account != lease.binding.account
                or (not tel and handle not in result.handles)
                or (
                    tel
                    and (
                        tel == number(lease.binding.account)
                        or tel[1:] + "@s.whatsapp.net" not in verified(result)
                    )
                )
            ):
                raise PairError("WhatsApp could not verify that address.")

    async def contacts(self, *, include_chats=False):
        async with self._io:
            lease = self._lease
            if not self._bridge or not lease or lease.binding.mode != "personal":
                raise PairError("Link a personal account first.")
            if not self._can_list_contacts:
                return []
            account = lease.binding.account
            directory = await self._exchange(
                Lookup(account=account, numbers=[], groups=False, contacts=True),
                lease,
                lease.binding.permission,
            )
            if not isinstance(directory, Directory) or directory.account != account:
                raise ProtocolError
            names = dict(directory.contacts)
        if include_chats:
            async for record in self.store.records(lease.generation, "established"):
                if len(names) >= 2048:
                    break
                if record["link_id"] != lease.link_id:
                    raise ProtocolError
                if direct(record["ref"]) and record["value"] is True:
                    names.setdefault(record["ref"], "")
            if self._lease is not lease or self._stop.is_set():
                raise ProtocolError
        return [
            {"handle": number(jid) or jid, "label": name}
            for jid, name in names.items()
            if direct(jid) and jid != account
        ]

    async def groups(self):
        async with self._io:
            lease = self._lease
            if not self._bridge or not lease or lease.binding.mode != "personal":
                raise PairError("Link a personal account first.")
            directory = await self._lookup(lease, include_people=False)
            counts = Counter(group_title(g) for g in directory.groups)
            seen = Counter()
            choices = []
            for group in sorted(directory.groups, key=lambda g: g.jid):
                title = group_title(group)
                label = title
                if counts[title] > 1:
                    seen[title] += 1
                    label = f"{title} ({seen[title]} of {counts[title]})"
                    if group.members:
                        label += f" · {group.members} members"
                choices.append({"handle": group_key(directory.account, group.jid), "label": label})
            return choices

    async def refresh_scope(self, *, confirm=None, restoring=False):
        if confirm is not None and (
            not self._lease
            or self._lease.generation != confirm
            or self._lease.binding.mode != "personal"
        ):
            raise PairError("The linked account changed. Check Contacts again.")
        self.invalidate()
        epoch = self._epoch
        async with self._io:
            lease = self._lease
            if not lease or not self._bridge or self._stop.is_set():
                if confirm is not None:
                    raise PairError("Reconnect WhatsApp first.")
                return
            binding = lease.binding
            if confirm is not None and (confirm != lease.generation or binding.mode != "personal"):
                raise PairError("The linked account changed. Check Contacts again.")
            if not binding.confirmed and confirm is None:
                return
            await self._control(self._bridge, lease, "pause")
            directory = await self._lookup(lease)
            updated = binding.model_copy(
                update={
                    "confirmed": True,
                    "permission": binding.permission + 1,
                    "mapping_revision": binding.mapping_revision + int(not restoring),
                }
            )
            scope = snapshot(updated, self.config.contacts, directory)
            await self.store.update(lease, updated)
            result = await self._exchange(scope, lease, updated.permission)
            if (
                not isinstance(result, Status)
                or result.account != binding.account
                or result.error
                or result.state != "disconnected"
            ):
                raise ProtocolError
            if epoch == self._epoch:
                self.directory = directory
                self.access = Access(scope, lease.generation, updated.permission)
                if self.sync and self._can_sync:
                    self.state = "syncing"
                    self.sync.start(self.access)
                    if self.delivery:
                        self.delivery.start()

    async def _request(self, bridge, lease, kind):
        async with self._io:
            return await self._control(bridge, lease, kind)

    async def _control(self, bridge: Transport, lease: Lease, kind: str) -> Status:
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
            if kind in ("restore", "ping", "pause"):
                if kind == "restore" and not loaded:
                    raise ProtocolError
                if result.account != binding.account:
                    raise RecoveryRequired
                if result.state != "disconnected" or result.error:
                    raise ProtocolError
            elif result.state != "disconnected" or (result.error and kind != "unlink"):
                raise ProtocolError
            return result
