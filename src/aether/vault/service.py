"""Boot-local lease requests and atomic grant installation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from secrets import randbelow, token_bytes
from typing import Any

from .delegate import CloudflareDelegate
from .errors import VaultProtocolError
from .jobs import JobClaim, claim, release, running
from .lease_work import LeaseWork
from .native import NativeKeyHandle
from .native_grant import NativeBootKey, NativeIngressKey
from .policy import policy
from .registry import ROTATION_LOOKUP_DOMAINS
from .schema import (
    HISTORICAL_LOOKUP_CATEGORIES,
    ID_BYTES,
    NONCE_BYTES,
    b64u_decode,
    b64u_encode,
    canonical_bytes,
    validate_lease_request,
    validate_use_case,
)
from .scope import KeyScope, VaultClosed, normalize_refs
from .signing import RequestSigner
from .store import ServingBoot, VaultStore

Ref = tuple[str, int]
_READ_OLD = frozenset({"drain", "panel_read", "maintenance"})


@dataclass(frozen=True)
class Installation:
    """Verified pairing and manifest snapshot for the serving generation."""

    vault_id: bytes
    device_id: bytes
    generation: int
    epoch: int
    digest: bytes
    server_kid: str
    phone_public: bytes
    entries: Mapping[Ref, str]
    historical_domains: frozenset[str] = frozenset()
    origin: str | None = None


@dataclass(eq=False)
class LeaseTicket:
    """A single admitted task's request and eventual scoped grant."""

    body: dict[str, Any]
    sent: float
    accept_deadline: float
    writes: dict[Ref, int]
    ready: asyncio.Event
    timer: asyncio.TimerHandle | None = None
    scope: KeyScope | None = None
    error: str = "expired_request"
    previous: LeaseTicket | None = None
    renewal_at: float = 0
    expires: float = 0
    wall_expires: int = 0

    async def wait(self) -> KeyScope:
        await self.ready.wait()
        if self.scope is None or self.scope.closed:
            raise VaultProtocolError(self.error)
        return self.scope


class LeaseService:
    """Serve only requests created by this boot for admitted work."""

    def __init__(
        self,
        store: VaultStore,
        boot: ServingBoot,
        installation: Installation,
        signer: RequestSigner,
        *,
        delegate: CloudflareDelegate | None = None,
        authorization: dict | None = None,
        wall: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if signer.kid != installation.server_kid:
            raise VaultProtocolError("bad_signature")
        if boot.lost.is_set():
            raise VaultProtocolError("stale_generation")
        self._store = store
        self._boot = boot
        self._authorization_revision = boot.authorization_revision
        self._installation = installation
        self._delegate = delegate
        self._authorization = authorization
        self._permit: ContextVar[dict | None] = ContextVar("credential_permit", default=None)
        self._jobs: dict[bytes, tuple[bytes, bytes]] = {}
        self._claims: dict[bytes, JobClaim] = {}
        self._delegate_retry_at = 0.0
        self._delegate_failure_count = 0
        self._delegate_probe = False
        self._wall = wall
        self._monotonic = monotonic
        self._boottime = (
            (lambda: time.clock_gettime(time.CLOCK_BOOTTIME))
            if monotonic is time.monotonic and hasattr(time, "CLOCK_BOOTTIME")
            else monotonic
        )
        self._clock_offset = (wall() - monotonic(), self._boottime() - monotonic())
        self._boot_id = b64u_encode(token_bytes(ID_BYTES))
        self._recipient = NativeBootKey()
        self._tickets: dict[bytes, LeaseTicket] = {}
        self._renewals: dict[bytes, LeaseTicket] = {}
        self._owners: dict[bytes, tuple[asyncio.Task, asyncio.Event]] = {}
        self._closed = False
        self._watch = asyncio.create_task(self._watch_leadership())

    @property
    def authorization(self) -> dict | None:
        return self._authorization

    @property
    def installation(self) -> Installation:
        return self._installation

    @property
    def closed(self) -> bool:
        return self._closed

    def panel_etag(self, dependencies: tuple[str, ...], resource: str) -> str | None:
        self._require_live()
        return None

    async def _watch_leadership(self) -> None:
        await self._boot.lost.wait()
        self.close()

    def _require_live(self) -> None:
        offsets = (self._wall() - self._monotonic(), self._boottime() - self._monotonic())
        if (
            self._closed
            or self._boot.lost.is_set()
            or self._authorization_revision != self._boot.authorization_revision
            or any(
                abs(current - previous) >= 1
                for current, previous in zip(offsets, self._clock_offset, strict=True)
            )
        ):
            self.close()
            raise VaultProtocolError("stale_generation")
        self._clock_offset = offsets

    def _fence(self, *, check: Callable[[], None] | None = None, require_delegate: bool = True):
        self._require_live()
        item = self._installation
        delegation = None
        permit = self._permit.get() if require_delegate else None
        if (
            permit is None
            and require_delegate
            and self._authorization is not None
            and self._authorization["state"] == "active"
        ):
            delegation = (
                b64u_decode(self._authorization["grant"], field="grant", length=ID_BYTES),
                self._authorization["sequence"],
            )
        return self._boot.transaction(
            vault_id=item.vault_id,
            generation=item.generation,
            epoch=item.epoch,
            manifest_digest=item.digest,
            check=check,
            **({"delegation": delegation} if delegation is not None else {}),
            **(
                {"credential_permit": b64u_decode(permit["grant"], field="permit", length=ID_BYTES)}
                if permit is not None
                else {}
            ),
        )

    async def begin(
        self,
        *,
        task: bytes,
        operation: str,
        use_case: str,
        refs: Iterable[Ref],
        ttl: int,
        writes: Mapping[Ref, int] | None = None,
    ) -> LeaseTicket:
        auth = self._require_authorization()
        if (operation == "credential_write") != bool(auth.get("permit")):
            raise VaultProtocolError("bad_scope")
        refs = normalize_refs(refs)
        allowed = validate_use_case(use_case, operation)
        if operation == "maintenance" or not refs or any(cat not in allowed for cat, _ in refs):
            raise VaultProtocolError("bad_scope")
        item = self._installation
        categories = {cat for cat, _ in refs}
        if any(
            HISTORICAL_LOOKUP_CATEGORIES[domain] in categories for domain in item.historical_domains
        ):
            raise VaultProtocolError("category_unavailable")
        writes = dict(writes or {})
        for ref in refs:
            status = item.entries.get(ref)
            if status != "active" and (
                status != "read_only" or operation not in _READ_OLD or ref in writes
            ):
                raise VaultProtocolError("bad_scope")
        if set(writes) - set(refs) or any(
            cat == "ingress" or type(count) is not int or count <= 0
            for (cat, _), count in writes.items()
        ):
            raise VaultProtocolError("bad_scope")
        async with self._fence():
            pass
        self._require_live()
        current = self._tickets.get(task)
        wire_refs = [{"cat": cat, "ver": ver} for cat, ver in refs]
        if current is not None:
            body = current.body
            if (body["operation"], body["use_case"], body["refs"], body["ttl"], current.writes) != (
                operation,
                use_case,
                wire_refs,
                ttl,
                writes,
            ):
                raise VaultProtocolError("conflict")
            return current
        ticket = self._new_ticket(task, operation, use_case, wire_refs, ttl, writes)
        await self._issue(task, ticket)
        return ticket

    def _new_ticket(self, task, operation, use_case, wire_refs, ttl, writes, *, previous=None):
        item = self._installation
        sent, iat = self._monotonic(), int(self._wall())
        window = policy().accept_window_seconds
        body = {
            "v": 1,
            "type": "lease_request",
            "vault": b64u_encode(item.vault_id),
            "device": b64u_encode(item.device_id),
            "epoch": item.epoch,
            "boot": self._boot_id,
            "task": b64u_encode(task),
            "operation": operation,
            "use_case": use_case,
            "request": b64u_encode(token_bytes(ID_BYTES)),
            "nonce": b64u_encode(token_bytes(NONCE_BYTES)),
            "iat": iat,
            "accept_until": iat + window,
            "refs": wire_refs,
            "ttl": ttl,
            "epk": b64u_encode(self._recipient.public),
            "manifest_digest": b64u_encode(item.digest),
        }
        validate_lease_request(body)
        deadline = sent + min(window, ttl)
        ticket = LeaseTicket(
            body,
            sent,
            deadline,
            writes,
            asyncio.Event(),
            previous=previous,
        )
        ticket.timer = asyncio.get_running_loop().call_later(
            deadline - sent, self._expire, task, ticket
        )
        (self._tickets if previous is None else self._renewals)[task] = ticket
        return ticket

    @asynccontextmanager
    async def permitted_work(self, auth: dict, **kwargs) -> AsyncIterator[LeaseWork]:
        marker = self._permit.set(auth)
        try:
            async with self.work(
                **kwargs,
                operation="credential_write",
                admission_id=b64u_decode(auth["grant"], field="permit", length=16),
                job_fingerprint=b64u_decode(auth["fingerprint"], field="fingerprint", length=32),
            ) as work:
                yield work
        finally:
            self._permit.reset(marker)

    @asynccontextmanager
    async def work(
        self,
        *,
        operation: str,
        use_case: str,
        refs: Iterable[Ref],
        ttl: int,
        writes: Mapping[Ref, int] | None = None,
        grant_wait: float | None = None,
        job_id: bytes | None = None,
        job_fingerprint: bytes | None = None,
        admission_id: bytes | None = None,
    ) -> AsyncIterator[LeaseWork]:
        """Own all work and renewals under one task and one stable key scope."""
        owner = asyncio.current_task()
        assert owner is not None
        task = token_bytes(ID_BYTES)
        done = asyncio.Event()
        self._owners[task] = (owner, done)
        requested = tuple(refs)
        if job_fingerprint is None:
            shape = [operation, use_case, sorted(requested)]
            job_fingerprint = sha256(canonical_bytes(shape)).digest()
        self._jobs[task] = (job_id or admission_id or task, job_fingerprint)
        reason = "interrupted"
        claimed = None
        try:
            if job_id is not None:
                claimed = await claim(self, job_id, job_fingerprint, task)
                self._claims[task] = claimed
            timeout = asyncio.timeout(grant_wait)
            try:
                async with timeout:
                    ticket = await self.begin(
                        task=task,
                        operation=operation,
                        use_case=use_case,
                        refs=requested,
                        ttl=ttl,
                        writes=writes,
                    )
                    scope = await ticket.wait()
            except TimeoutError:
                if not timeout.expired():
                    raise
                raise VaultProtocolError("expired_request") from None
            async with LeaseWork(self, scope, ticket, claimed).running() as work:
                yield work
        except VaultProtocolError as exc:
            reason = exc.code
            raise
        finally:
            self.end(task)
            try:
                if claimed is not None:
                    await release(self._store.pool, claimed, reason)
            finally:
                self._owners.pop(task, None)
                self._jobs.pop(task, None)
                self._claims.pop(task, None)
                done.set()

    async def _renew(self, task: bytes, previous: LeaseTicket) -> LeaseTicket:
        if self._permit.get() is not None:
            raise VaultProtocolError("expired_request")
        async with self._fence():
            pass
        self._require_live()
        if (
            self._tickets.get(task) is not previous
            or previous.scope is None
            or previous.scope.closed
        ):
            raise VaultProtocolError("conflict")
        self._check_scope(task, previous, previous.expires)
        body = previous.body
        ticket = self._new_ticket(
            task,
            body["operation"],
            body["use_case"],
            body["refs"],
            body["ttl"],
            previous.writes,
            previous=previous,
        )
        await self._issue(task, ticket)
        return ticket

    def _require_authorization(self) -> dict:
        auth = self._permit.get() or self._authorization
        if self._delegate is None or auth is None or auth["state"] == "pending":
            raise VaultProtocolError("delegate_setup_required")
        if auth["state"] != "active":
            raise VaultProtocolError("authorization_revoked")
        if auth["exp"] <= self._wall():
            raise VaultProtocolError("authorization_expired")
        return auth

    async def _issue(self, task: bytes, ticket: LeaseTicket) -> None:
        try:
            auth = self._require_authorization()
            if self._monotonic() < self._delegate_retry_at or self._delegate_probe:
                raise VaultProtocolError("delegate_unavailable")
            client = self._delegate
            assert client is not None
            job, fingerprint = self._jobs.get(
                task, (task, sha256(canonical_bytes(ticket.body["refs"])).digest())
            )
            probe = self._delegate_failure_count > 0
            if probe:
                self._delegate_probe = True
            try:
                body = await client.issue(
                    ticket.body,
                    auth,
                    job=b64u_encode(job),
                    job_fingerprint=b64u_encode(fingerprint),
                    renew=ticket.previous is not None,
                )
            except VaultProtocolError as exc:
                if exc.code == "delegate_unavailable":
                    self._delegate_failure_count = min(6, self._delegate_failure_count + 1)
                    base = 2**self._delegate_failure_count
                    pause = max(base + randbelow(base), exc.retry_after)
                    self._delegate_retry_at = self._monotonic() + pause
                raise
            finally:
                if probe:
                    self._delegate_probe = False
            self._delegate_failure_count = 0
            self._delegate_retry_at = 0
            wall, mono = self._wall(), self._monotonic()
            if wall >= body["exp"] or body["iat"] > wall + policy().clock_skew_seconds:
                raise VaultProtocolError("expired_request")
            ticket.wall_expires = body["exp"]
            expires = min(mono + body["exp"] - wall, ticket.sent + ticket.body["ttl"])
            if ticket.previous is None and task in self._claims:
                await running(self, self._claims[task])
            await self._install(task, ticket, body, expires)
        except BaseException:
            self._reject(task, ticket, "expired_request")
            raise

    def _active(self, ticket: LeaseTicket) -> bool:
        return (
            self._monotonic() < ticket.accept_deadline
            and self._wall() < ticket.body["accept_until"]
        )

    async def _install(
        self, task: bytes, ticket: LeaseTicket, body: dict[str, Any], expires: float
    ) -> None:
        vault_id = self._installation.vault_id
        writes = {}
        if ticket.writes:
            async with self._fence() as connection:
                writes = {
                    (cat, ver): await self._store.reserve_aead(
                        vault_id=vault_id,
                        cat=cat,
                        ver=ver,
                        count=count,
                        connection=connection,
                    )
                    for (cat, ver), count in ticket.writes.items()
                }
                self._check_install(task, ticket, expires)
        async with self._boot.publication:
            async with self._fence() as conn:
                if task in self._claims:
                    await self._claims[task].lock(conn)
            self._check_install(task, ticket, expires)
            # Revocation can see every opened slot before this coroutine yields.
            slots = self._recipient.open_delegate_slots(body)
            try:
                self._check_install(task, ticket, expires)
                self._publish(task, ticket, slots, writes, expires)
            except BaseException:
                for slot in slots.values():
                    slot.close()
                raise

    def _publish(self, task, ticket, slots, writes, expires) -> None:
        vault_id = self._installation.vault_id
        handles = {
            ref: NativeIngressKey(ref[1], slot)
            if ref[0] == "ingress"
            else NativeKeyHandle(
                vault_id=vault_id, cat=ref[0], ver=ref[1], slot=slot, writes=writes.get(ref)
            )
            for ref, slot in slots.items()
        }

        lookups = {}
        try:
            if ticket.body["operation"] == "drain":
                for ref, handle in tuple(handles.items()):
                    registered = ROTATION_LOOKUP_DOMAINS.get(ref[0])
                    if registered is None or self._installation.entries[ref] != "read_only":
                        continue
                    assert isinstance(handle, NativeKeyHandle)
                    _, function, domain = registered
                    try:
                        lookups[ref] = handle.historical_lookup(function, domain.namespace)
                    finally:
                        handle.close()
                    del handles[ref]

            def guard():
                self._check_scope(task, ticket, expires)

            if ticket.previous is None:
                ticket.scope = KeyScope(
                    vault_id=vault_id,
                    task=task,
                    operation=ticket.body["operation"],
                    handles=handles,
                    guard=guard,
                    rotation_lookups=lookups,
                )
            else:
                previous = ticket.previous
                assert previous.scope is not None
                previous.scope._renew(handles, guard, lookups)
                ticket.scope = previous.scope
                previous.scope = None
                if previous.timer is not None:
                    previous.timer.cancel()
                self._renewals.pop(task)
                self._tickets[task] = ticket
                ticket.previous = None
        except BaseException:
            for handle in lookups.values():
                handle.close()
            raise
        if ticket.timer is not None:
            ticket.timer.cancel()
        ticket.timer = asyncio.get_running_loop().call_later(
            expires - self._monotonic(),
            self._expire,
            task,
            ticket,
        )
        now = self._monotonic()
        rules = policy()
        ticket.expires = expires
        ticket.renewal_at = (
            now + (expires - now) * rules.renewal_numerator / rules.renewal_denominator
        )
        ticket.ready.set()

    def _check_install(self, task: bytes, ticket: LeaseTicket, expires: float) -> None:
        self._require_live()
        outstanding = self._renewals if ticket.previous is not None else self._tickets
        if outstanding.get(task) is not ticket:
            raise VaultProtocolError("conflict")
        if ticket.previous is not None and self._monotonic() >= ticket.previous.expires:
            self._expire(task, ticket.previous)
            raise VaultProtocolError("expired_request")
        if (
            not self._active(ticket)
            or self._monotonic() >= expires
            or (ticket.wall_expires and self._wall() >= ticket.wall_expires)
        ):
            raise VaultProtocolError("expired_request")

    def _expire(self, task: bytes, ticket: LeaseTicket) -> None:
        self._reject(task, ticket, "expired_request")

    def _reject(self, task: bytes, ticket: LeaseTicket, code: str) -> None:
        if self._tickets.get(task) is ticket:
            self._finish(task, code)
            if ticket.scope is not None:
                self._cancel_owner(task)
        elif self._renewals.get(task) is ticket:
            self._close_ticket(self._renewals.pop(task), code)

    def _check_scope(self, task: bytes, ticket: LeaseTicket, expires: float) -> None:
        try:
            self._require_live()
        except VaultProtocolError as exc:
            raise VaultClosed("the serving boot lost leadership or clock continuity") from exc
        if self._monotonic() >= expires or (
            ticket.wall_expires and self._wall() >= ticket.wall_expires
        ):
            self._expire(task, ticket)
            raise VaultClosed("the task grant expired")

    def end(self, task: bytes) -> None:
        """Fence a completing or cancelled task before it can accept another grant."""
        self._finish(task, "conflict")

    def _finish(self, task: bytes, code: str) -> None:
        for tickets in (self._tickets, self._renewals):
            if ticket := tickets.pop(task, None):
                self._close_ticket(ticket, code)

    @staticmethod
    def _close_ticket(ticket: LeaseTicket, code: str) -> None:
        if ticket.timer is not None:
            ticket.timer.cancel()
        if ticket.scope is not None:
            ticket.scope.close()
        ticket.error = code
        ticket.ready.set()

    def _cancel_owner(self, task: bytes) -> None:
        pair = self._owners.get(task)
        if pair is not None and pair[0] is not asyncio.current_task():
            pair[0].cancel()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if asyncio.current_task() is not self._watch:
            self._watch.cancel()
        for task in list(self._tickets):
            self._finish(task, "stale_generation")
        for task in self._owners:
            self._cancel_owner(task)
        self._recipient.close()

    async def drain(self) -> None:
        """Fence immediately, then wait for owned tasks and their resources to settle."""
        self.close()
        await asyncio.gather(*(done.wait() for _, done in self._owners.values()))
