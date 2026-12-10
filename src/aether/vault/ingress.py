"""Receive sealed deliveries independently from the phone's lease state."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from secrets import token_bytes
from time import monotonic
from typing import Any, Literal

import asyncpg
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
from pyhpke import AEADId, CipherSuite, KDFId, KEMId, KEMKey

from ..agent.traces import ALERT, Traces
from ..alerts.engine import AlertEngine
from ..alerts.notifications import AlertNotifications
from ..alerts.store import AlertStore
from ..authz.audit import AuditLog
from ..db_resilience import DatabaseUnavailable
from ..media.store import MediaStore
from ..memory.deliveries import SENT, Deliveries
from ..memory.entities import Sender
from ..memory.events import EventStore, is_allowlisted
from ..memory.inbound import DbInboundStates
from ..memory.storage import queue_chat_index
from .errors import VaultProtocolError
from .jobs import enqueue
from .lease_work import LeaseWork
from .runtime import VaultRuntime, verified_manifest
from .schema import (
    DIGEST_BYTES,
    ID_BYTES,
    PROTOCOL_VERSION,
    X25519_BYTES,
    b64u_decode,
    b64u_encode,
    canonical_bytes,
    loads_strict,
)
from .scope import KeyScope
from .service import LeaseService
from .store import VaultStore

_CHUNK_BYTES = 256 * 1024
_INFO = b"aether/v1/ingress"
_SUITE = CipherSuite.new(KEMId.DHKEM_X25519_HKDF_SHA256, KDFId.HKDF_SHA256, AEADId.AES256_GCM)


@dataclass(frozen=True)
class TransportDelivery:
    """Output of a trusted adapter's transport authentication.

    The token is an opaque, stable identifier scoped to the authenticated
    transport. Source and routing identities belong inside the event.
    """

    receipt_token: bytes
    event: dict[str, Any]
    attachment_bytes: int
    conversation_token: bytes | None = None


Authenticate = Callable[[], Awaitable[TransportDelivery]]
Authorize = Callable[[asyncpg.Connection, bytes], Awaitable[None]]
Apply = Callable[
    [asyncpg.Connection, KeyScope, dict[str, Any], AsyncIterable[bytes]], Awaitable[None]
]
DrainResult = Literal["absent", "waiting", "drained", "quarantined"]
Reply = Callable[[LeaseService, LeaseWork, dict[str, Any]], Awaitable[bool]]
_INGRESS_SOURCES = frozenset({"telegram", "discord", "web"})

# How a listener asks for its surface's live toggle and token: the answer is
# (enabled, token), and a token is never held without asking again.
SurfaceSetting = Callable[[], Awaitable[tuple[bool, str]]]


class _Poison(Exception):
    """An invalid stored group whose original ciphertext should be retained."""


class _AlreadySettled(Exception):
    """Undo staged attachments for a duplicate or forgotten event."""


def sealed_destination(config_path: str | None) -> Apply:
    """Persist a normalized delivery using the drain's fenced transaction."""
    from .keyed_work import TransactionPool, local_action_agent, scoped_config

    async def persist(conn, scope, event, stream) -> None:
        source = event.get("source")
        source_id = event.get("source_id")
        kind = event.get("kind", "message")
        if (
            not isinstance(source, str)
            or source not in _INGRESS_SOURCES
            or not all(isinstance(value, str) and value for value in (source_id, kind))
        ):
            raise _Poison()
        sender_data = event.get("sender")
        sender = None
        if sender_data is not None:
            if not isinstance(sender_data, dict) or not all(
                isinstance(sender_data.get(key), str) and sender_data[key]
                for key in ("platform", "handle")
            ):
                raise _Poison()
            provider_id = sender_data.get("provider_id")
            if provider_id is not None and (
                not isinstance(provider_id, str)
                or not provider_id.isascii()
                or not provider_id.isdigit()
                or provider_id.startswith("0")
            ):
                raise _Poison()
            aliases = () if provider_id is None else (f"id:{provider_id}",)
            sender = Sender(sender_data["platform"], sender_data["handle"], aliases)
        try:
            occurred = event.get("occurred_at")
            when = datetime.fromisoformat(occurred) if occurred is not None else None
        except (TypeError, ValueError):
            raise _Poison() from None
        if when is not None and when.utcoffset() is None:
            raise _Poison()
        attachments = event.get("attachments", [])
        if not isinstance(attachments, list) or any(
            not isinstance(item, dict)
            or type(item.get("length")) is not int
            or item["length"] <= 0
            or not isinstance(item.get("filename", ""), str)
            for item in attachments
        ):
            raise _Poison()

        versions = dict(scope.refs)
        pool = TransactionPool(conn)
        for category in ("operations", "memory", *(("media",) if attachments else ())):
            if category not in versions:
                raise VaultProtocolError("bad_scope")
        config = await scoped_config(pool, scope, versions["operations"], config_path)
        audit = AuditLog.scoped(pool, scope, ver=versions["operations"])
        events = EventStore.scoped(pool, scope, audit, config.contacts, ver=versions["memory"])
        payload = {key: value for key, value in event.items() if key != "attachments"}
        if not is_allowlisted(config.contacts, source, sender):
            async for _ in stream:
                pass
            await events.ingest(source=source, kind=kind, payload={}, sender=sender)
            return

        body = aiter(stream)
        media_ids = []
        pending = memoryview(b"")
        try:
            async with conn.transaction():
                for item in attachments:
                    data = bytearray()
                    while len(data) < item["length"]:
                        if not pending:
                            pending = memoryview(await anext(body, b""))
                            if not pending:
                                raise _Poison()
                        length = min(item["length"] - len(data), len(pending))
                        data.extend(pending[:length])
                        pending = pending[length:]
                    media = MediaStore.scoped(pool, scope, config.media, ver=versions["media"])
                    ref = await media.put(
                        bytes(data), filename=item.get("filename", ""), origin=source, evict=False
                    )
                    media_ids.append(ref.media_id)
                if pending or await anext(body, None) is not None:
                    raise _Poison()
                if media_ids:
                    payload["media_id"] = media_ids[0]
                    payload["media_ids"] = media_ids
                result = await events.ingest(
                    source=source,
                    kind=kind,
                    payload=payload,
                    sender=sender,
                    occurred_at=when,
                    dedup_key=source_id,
                )
                if not result.stored:
                    raise _AlreadySettled()
                if kind == "message":
                    chat_ref = event.get("chat_ref")
                    message_id = event.get("message_id")
                    if isinstance(chat_ref, str) and isinstance(message_id, str):
                        inbound = DbInboundStates.scoped(pool, scope, ver=versions["operations"])
                        await inbound.record(source, chat_ref, message_id, key=source_id)
                if (
                    event.get("admitted_at")
                    and kind == "message"
                    and payload.get("text")
                    and source in {"telegram", "discord"}
                    and (sender_data or {}).get("provider_id")
                ):
                    await queue_chat_index(conn, result.event_id)
                if config.alerts.enabled and result.event_id is not None:
                    event_row = await events.get(result.event_id)
                    ver = versions["operations"]
                    engine = AlertEngine(
                        config=config,
                        store=AlertStore.scoped(pool, scope, audit, ver=ver),
                        notifications=AlertNotifications.scoped(pool, scope, ver=ver),
                        timezone=config.memory.default_timezone,
                    )
                    agent, _ = local_action_agent(pool, scope, versions, config)
                    engine.attach_action_runner(agent._run_alert_action)

                    async def trace_notification(alert, event):
                        try:
                            await Traces.scoped(pool, scope, ver=ver).create(
                                kind=ALERT,
                                label=alert.title,
                                payload={
                                    "alert": {"title": alert.title},
                                    "event": {
                                        "source": event.source,
                                        "kind": event.kind,
                                        "line": agent._event_line(event),
                                    },
                                    "model_steps": [],
                                    "chat_output": [],
                                },
                            )
                        except Exception as exc:
                            logging.getLogger(__name__).warning(
                                "Could not save the alert trace (%s).", type(exc).__name__
                            )

                    if event_row is not None:
                        try:
                            async with conn.transaction():
                                await engine.evaluate_event(
                                    event_row, on_notification=trace_notification
                                )
                        except Exception as exc:
                            logging.getLogger(__name__).warning(
                                "Could not evaluate alerts for the delivery (%s).",
                                type(exc).__name__,
                            )
        except _AlreadySettled:
            return

    return persist


def _header(vault: bytes, queue: bytes, ver: int, part: int, kind: str) -> bytes:
    return canonical_bytes(
        {
            "v": PROTOCOL_VERSION,
            "vault": b64u_encode(vault),
            "queue_id": b64u_encode(queue),
            "ingress_ver": ver,
            "part": part,
            "kind": kind,
        }
    )


async def _chunks(stream: AsyncIterable[bytes]) -> AsyncIterator[bytes]:
    pending = bytearray()
    async for data in stream:
        remaining = memoryview(data)
        while remaining:
            length = min(_CHUNK_BYTES - len(pending), len(remaining))
            pending.extend(remaining[:length])
            remaining = remaining[length:]
            if len(pending) == _CHUNK_BYTES:
                yield bytes(pending)
                pending.clear()
    if pending:
        yield bytes(pending)


class Ingress:
    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        quota_bytes: int,
        accept_seconds: float = 60,
        apply: Apply | None = None,
        reply: Reply | None = None,
    ) -> None:
        if quota_bytes <= 0 or accept_seconds <= 0:
            raise ValueError("ingress quota and timeout must be positive")
        self._store = VaultStore(pool)
        self._quota_bytes = quota_bytes
        self._accept_seconds = accept_seconds
        self._apply = apply
        self._reply = reply

    async def accept(
        self,
        stream: AsyncIterable[bytes],
        authenticate: Authenticate,
        *,
        authorize: Authorize | None = None,
    ) -> bytes:
        delivery = await authenticate()
        if (
            not isinstance(delivery.receipt_token, bytes)
            or len(delivery.receipt_token) != DIGEST_BYTES
            or not isinstance(delivery.event, dict)
            or type(delivery.attachment_bytes) is not int
            or delivery.attachment_bytes < 0
            or (
                delivery.conversation_token is not None
                and (
                    not isinstance(delivery.conversation_token, bytes)
                    or len(delivery.conversation_token) != DIGEST_BYTES
                )
            )
        ):
            raise VaultProtocolError("bad_field")
        try:
            async with asyncio.timeout(self._accept_seconds), self._store.accepting() as conn:
                return await self._accept(conn, stream, delivery, authorize)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, DatabaseUnavailable, TimeoutError):
            raise VaultProtocolError("transient") from None

    async def notice(
        self, receipt: bytes, conversation: bytes, send: Callable[[], Awaitable[None]]
    ) -> None:
        claimed = await self._store.claim_ingress_notice(receipt, conversation)
        if claimed is None:
            return
        async with (
            asyncio.timeout(5),
            self._store.sending_ingress_notice(
                claimed["vault_id"], claimed["epoch"], conversation
            ) as admitted,
        ):
            if admitted:
                await send()

    async def received(self, token: bytes) -> bool:
        return await self._store.has_ingress_receipt(token)

    async def _accept(
        self,
        conn: asyncpg.Connection,
        stream: AsyncIterable[bytes],
        delivery: TransportDelivery,
        authorize: Authorize | None,
    ) -> bytes:
        row = await self._store.ingress_installation(conn)
        if row is None:
            raise VaultProtocolError("unpaired")
        vault = row["vault_id"]
        if authorize is not None:
            await authorize(conn, vault)
        token = delivery.receipt_token
        existing = await self._store.ingress_receipt(conn, vault, token)
        if existing is not None:
            return existing

        manifest = verified_manifest(row)
        ver = next(
            entry["ver"]
            for entry in manifest["entries"]
            if entry["cat"] == "ingress" and entry["status"] == "active"
        )
        public = next(item["public"] for item in manifest["ingress_public"] if item["ver"] == ver)
        raw_key = b64u_decode(public, field="ingress public key", length=X25519_BYTES)
        recipient = KEMKey.from_pyca_cryptography_key(X25519PublicKey.from_public_bytes(raw_key))
        queue = token_bytes(ID_BYTES)
        available = self._quota_bytes - await self._store.ingress_bytes(conn, vault)
        if available <= delivery.attachment_bytes:
            raise VaultProtocolError("transient")
        await self._store.reserve_ingress(conn, vault, queue, ver)
        stored = 0

        async def write(part: int, kind: str, clear: bytes) -> None:
            nonlocal stored
            enc, context = _SUITE.create_sender_context(recipient, _INFO)
            ct = context.seal(clear, _header(vault, queue, ver, part, kind))
            box = canonical_bytes({"enc": b64u_encode(enc), "ct": b64u_encode(ct)})
            stored += len(box)
            if stored > available:
                raise VaultProtocolError("transient")
            await self._store.write_ingress_part(conn, queue, part, kind, box)

        hashes = []
        total = 0
        async for chunk in _chunks(stream):
            total += len(chunk)
            if total > delivery.attachment_bytes:
                raise VaultProtocolError("malformed")
            await write(len(hashes), "chunk", chunk)
            hashes.append(b64u_encode(sha256(chunk).digest()))
        if total != delivery.attachment_bytes:
            raise VaultProtocolError("transient")
        end = canonical_bytes({"hashes": hashes, "length": total, "event": delivery.event})
        await write(len(hashes), "end", end)
        if not await self._store.ingress_manifest_is_current(conn, vault, row["digest"]):
            raise VaultProtocolError("transient")
        await self._store.complete_ingress(
            conn, vault, token, queue, stored, delivery.conversation_token
        )
        await enqueue(
            conn,
            vault=vault,
            job=queue,
            fingerprint=token,
            epoch=row["epoch"],
            manifest=row["digest"],
            generation=row["generation"],
        )
        return queue

    async def drain(
        self,
        task: LeaseWork,
        queue_id: bytes,
        apply: Apply | None = None,
        *,
        service: LeaseService | None = None,
    ) -> DrainResult:
        captured = await self._capture(task, queue_id, apply, reply=service is not None)
        if not isinstance(captured, dict):
            return captured
        job = task.job
        if self._reply is None or job is None or service is None:
            raise VaultProtocolError("bad_scope")
        if job.checkpoint >= 2:
            from .keyed_work import TransactionPool

            async with task.transaction() as conn:
                deliveries = Deliveries.scoped(
                    TransactionPool(conn),
                    task.scope,
                    ver=dict(task.scope.refs)["operations"],
                )
                receipt = await deliveries.for_vault_job(job.job)
                await self._store.settle_ingress(conn, queue_id, poison=False)
                if receipt is not None and receipt.status == SENT and receipt.message_id:
                    await job.advance(conn, job.checkpoint, finished=True)
                else:
                    if receipt is not None:
                        await deliveries.mark_abandoned(
                            receipt.id, "Delivery could not be confirmed."
                        )
                    await job.review(conn)
            return "drained"
        delivered = await self._reply(service, task, captured)
        async with task.transaction() as conn:
            await self._store.settle_ingress(conn, queue_id, poison=False)
            if delivered or job.checkpoint == 1:
                await job.advance(conn, job.checkpoint, finished=True)
            else:
                await job.review(conn)
        return "drained"

    async def _capture(
        self,
        task: LeaseWork,
        queue_id: bytes,
        apply: Apply | None,
        *,
        reply: bool,
    ) -> DrainResult | dict[str, Any]:
        scope = task.scope
        destination = apply or self._apply
        if scope.operation != "drain" or destination is None:
            raise VaultProtocolError("bad_scope")
        async with task.transaction() as conn:
            row = await self._store.next_ingress(conn, scope.vault_id, queue_id)
            if row is None:
                return (
                    "waiting"
                    if await self._store.ingress_pending(conn, scope.vault_id, queue_id)
                    else "absent"
                )
            ver = row["ingress_ver"]

            async def open_part(part: int, kind: str) -> bytes:
                record = await self._store.ingress_part(conn, queue_id, part)
                if record is None or record["kind"] != kind:
                    raise _Poison()
                try:
                    box = loads_strict(record["ciphertext_enc"])
                    if not isinstance(box, dict) or set(box) != {"enc", "ct"}:
                        raise _Poison()
                    enc = b64u_decode(box["enc"], field="enc", length=X25519_BYTES)
                    ct = b64u_decode(box["ct"], field="ct")
                    return scope.open_ingress(
                        ver, enc, ct, _header(scope.vault_id, queue_id, ver, part, kind)
                    )
                except VaultProtocolError:
                    raise _Poison() from None

            try:
                if not row["complete"]:
                    raise _Poison()
                count = await self._store.ingress_part_count(conn, queue_id)
                if not count:
                    raise _Poison()
                try:
                    end = loads_strict(await open_part(count - 1, "end"))
                except VaultProtocolError:
                    raise _Poison() from None
                if (
                    not isinstance(end, dict)
                    or set(end) != {"hashes", "length", "event"}
                    or not isinstance(end["hashes"], list)
                    or len(end["hashes"]) != count - 1
                    or type(end["length"]) is not int
                    or not isinstance(end["event"], dict)
                ):
                    raise _Poison()
                total = 0
                for part, digest in enumerate(end["hashes"]):
                    chunk = await open_part(part, "chunk")
                    total += len(chunk)
                    if b64u_encode(sha256(chunk).digest()) != digest:
                        raise _Poison()
                if total != end["length"]:
                    raise _Poison()
            except _Poison:
                await self._store.settle_ingress(conn, queue_id, poison=True)
                if task.job is not None:
                    await task.job.advance(conn, task.job.checkpoint, finished=True)
                return "quarantined"

            end["event"]["admitted_at"] = row["created_at"].isoformat()
            if reply and task.job is not None and task.job.checkpoint:
                return end["event"]

            async def stream() -> AsyncIterator[bytes]:
                for part in range(count - 1):
                    yield await open_part(part, "chunk")

            try:
                async with conn.transaction(), aclosing(stream()) as chunks:
                    await destination(conn, scope, end["event"], chunks)
                    async for _ in chunks:
                        raise VaultProtocolError("bad_scope")
            except _Poison:
                await self._store.settle_ingress(conn, queue_id, poison=True)
                if task.job is not None:
                    await task.job.advance(conn, task.job.checkpoint, finished=True)
                return "quarantined"
            if (
                reply
                and task.job is not None
                and end["event"].get("source") in {"telegram", "discord"}
                and isinstance(end["event"].get("text"), str)
                and end["event"]["text"].strip()
            ):
                await task.job.advance(conn, 0)
                # The caller receives this event only after the capture transaction commits.
                result = end["event"]
            else:
                await self._store.settle_ingress(conn, queue_id, poison=False)
                if task.job is not None:
                    await task.job.advance(conn, task.job.checkpoint, finished=True)
                return "drained"
        task.job.checkpoint = 1
        return result

    async def drain_pending(self, service: LeaseService, row=None) -> DrainResult:
        from .keyed_work import active_refs, optional_workspace_work

        if row is None:
            heads = await self._store.ingress_heads(service.installation.vault_id, 1)
            if not heads:
                return "absent"
            row = heads[0]
        categories = (
            ("memory", "operations", "media") if row["has_media"] else ("memory", "operations")
        )
        authorization = service.authorization
        reply_needed = row["checkpoint"] > 0
        if reply_needed and self._reply is None:
            raise VaultProtocolError("category_unavailable")
        reply = reply_needed or (
            self._reply is not None
            and row["conversation_token"] is not None
            and authorization is not None
            and "ingress.reply" in authorization["use_cases"]
        )
        versions = active_refs(service, (*categories, "credentials") if reply else categories)
        ingress_version = row["ingress_ver"]
        if ingress_version is None:
            ingress_version = active_refs(service, ("ingress",))["ingress"]
        historical = await self._store.retained_event_refs(service.installation.vault_id)
        async with optional_workspace_work(
            service,
            operation="drain",
            use_case="ingress.reply" if reply else "ingress.drain",
            refs=[("ingress", ingress_version), *versions.items(), *historical],
            writes={ref: 64 for ref in versions.items() if ref[0] != "credentials"},
            workspace_writes=32,
            ttl=30,
            job_id=row["queue_id"],
            job_fingerprint=row["receipt_token"],
        ) as task:
            return await self.drain(task, row["queue_id"], service=service if reply else None)


async def watch_ingress(runtime: VaultRuntime, ingress: Ingress) -> None:
    prune_at = 0.0
    active = {}
    limit = 4

    async def drain(service, row):
        try:
            await ingress.drain_pending(service, row)
        except VaultProtocolError:
            pass
        except Exception:
            logging.getLogger(__name__).warning("An encrypted delivery remains pending.")

    try:
        while True:
            await asyncio.sleep(1)
            for key, task in list(active.items()):
                if task.done():
                    active.pop(key)
                    if not task.cancelled():
                        task.result()
            try:
                now = monotonic()
                if now >= prune_at:
                    prune_at = now + 60
                    await ingress._store.prune_waiting_ingress()
                service = runtime.serving()
                if len(active) < limit:
                    rows = await ingress._store.ingress_heads(
                        service.installation.vault_id, limit - len(active), active
                    )
                    for row in rows:
                        active[row["queue_id"]] = asyncio.create_task(drain(service, row))
            except (VaultProtocolError, asyncpg.PostgresError, DatabaseUnavailable):
                continue
    finally:
        for task in active.values():
            task.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)
