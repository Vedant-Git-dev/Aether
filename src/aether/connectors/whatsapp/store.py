"""One durable binding, a new fencing generation on every claim, and sealed per-link records."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import uuid4

from ...config import WhatsAppMode
from ...memory import storage
from ...memory.crypto import PURPOSE_CONTENT, PURPOSE_WHATSAPP_DEVICE, Cipher, CryptoError
from .protocol import Binding, Change, Key, Load, Model, Records, Reference, Save


class StaleSession(Exception):
    pass


class SessionInUse(StaleSession):
    pass


class RecoveryRequired(Exception):
    pass


@dataclass(repr=False)
class Lease:
    generation: int
    binding: Binding
    revision: int
    link_id: int = 0


class Progress(Model):
    chat: Reference
    oldest: str | None
    newest: str | None
    continuation: str | None
    pending_media: list[Reference]


def message_identity(account, chat, author, message_id):
    return json.dumps(["whatsapp", account, chat, author, message_id], separators=(",", ":"))


DEVICE = Key(namespace="device", ref="current")


class SessionStore:
    def __init__(self, pool, cipher: Cipher):
        self.pool = pool
        self.cipher = cipher

    async def bind(self, binding: Binding, device: str) -> None:
        if not device:
            raise RecoveryRequired
        initial = Change(**DEVICE.model_dump(), value=device)
        async with self.pool.acquire() as conn, conn.transaction():
            link_id = await storage.insert_whatsapp_link(conn, self.cipher, binding.model_dump())
            await self._write(conn, link_id, "whatsapp_keys", [initial.model_dump()])

    async def linked(self):
        row = await storage.whatsapp_link(self.pool)
        return bool(row and not row["revoked"])

    async def reserve(self):
        async with self.pool.acquire() as conn, conn.transaction():
            return await storage.reserve_whatsapp(conn, self.cipher)

    async def activate(self, generation, binding, device):
        from ...config_store import ConfigOverrides

        initial = Change(**DEVICE.model_dump(), value=device)
        async with self.pool.acquire() as conn, conn.transaction():
            link = await storage.save_whatsapp_binding(
                conn, self.cipher, generation, binding.model_dump(), activate=True
            )
            if not link:
                raise StaleSession
            await self._write(conn, link, "whatsapp_keys", [initial.model_dump()])
            if binding.challenge_id:
                identity = message_identity(
                    binding.account, binding.owner, binding.owner, binding.challenge_id
                )
                await storage.lock_messages(conn)
                await storage.forget_message(
                    conn, self.cipher, self.cipher.dedup_mac(b"dedup:" + identity.encode())
                )
            overrides = ConfigOverrides(conn, self.cipher)
            await overrides.upsert("messaging.whatsapp.mode", binding.mode)
            await overrides.upsert("messaging.whatsapp.enabled", True)

    async def update(self, lease, binding):
        async with self.pool.acquire() as conn, conn.transaction():
            if not await storage.save_whatsapp_binding(
                conn, self.cipher, lease.generation, binding.model_dump()
            ):
                raise StaleSession
            if binding.mapping_revision != lease.binding.mapping_revision:
                await storage.cancel_whatsapp(conn)
        lease.binding = binding

    async def claim(self, mode: WhatsAppMode) -> Lease | None:
        async with self.pool.acquire() as conn, conn.transaction():
            row = await storage.claim_whatsapp_link(conn)
            if not row:
                existing = await storage.whatsapp_link(conn)
                if existing and existing["revoked"]:
                    if not existing["leased"]:
                        await storage.purge_whatsapp_link(conn, existing["generation"])
                elif existing:
                    raise SessionInUse
                return None
            try:
                binding = Binding.model_validate(
                    self.cipher.decrypt_json(
                        row["binding_enc"], f"whatsapp_links:binding_enc:{row['id']}"
                    )
                )
            except (ValueError, CryptoError):
                raise RecoveryRequired from None
            if binding.mode != mode or not await storage.whatsapp_tokens_current(
                conn, self.cipher.key_id
            ):
                raise RecoveryRequired
            return Lease(row["generation"], binding, row["revision"], row["id"])

    async def renew(self, generation: int) -> None:
        if not await storage.renew_whatsapp_link(self.pool, generation):
            raise StaleSession

    async def release(self, generation: int):
        await storage.release_whatsapp_link(self.pool, generation)

    async def revoke(self, generation: int | None = None) -> int | None:
        if generation is None:
            row = await storage.whatsapp_link(self.pool)
            if not row:
                return None
            generation = row["generation"]
        async with self.pool.acquire() as conn, conn.transaction():
            if not await storage.revoke_whatsapp_link(conn, generation):
                raise StaleSession
            await storage.cancel_whatsapp(conn)
        return generation

    async def purge(self, generation: int):
        await storage.purge_whatsapp_link(self.pool, generation)

    async def _write(self, conn, link_id: int, table: str, changes: list[dict]):
        rows, deletes = [], []
        purpose = PURPOSE_WHATSAPP_DEVICE if table == "whatsapp_keys" else PURPOSE_CONTENT
        seen = set()
        for record in changes:
            token = storage.whatsapp_token(self.cipher, table, link_id, record)
            if token in seen:
                raise StaleSession
            seen.add(token)
            if record["value"] is None:
                deletes.append(token)
                continue
            row_id = uuid4()
            blob = self.cipher.encrypt_json(
                record | {"link_id": link_id}, f"{table}:record_enc:{row_id}", purpose=purpose
            )
            rows.append((row_id, link_id, token, blob, self.cipher.key_id))
        await storage.write_whatsapp_records(conn, table, rows, deletes)

    async def _read(self, conn, link_id: int, table: str, key: dict):
        token = storage.whatsapp_token(self.cipher, table, link_id, key)
        row = await storage.whatsapp_record(conn, table, token)
        if not row:
            return None
        try:
            record = self.cipher.decrypt_json(row["record_enc"], f"{table}:record_enc:{row['id']}")
            if (
                record["link_id"] != link_id
                or record["namespace"] != key["namespace"]
                or record["ref"] != key["ref"]
            ):
                raise RecoveryRequired
            return record["value"]
        except (ValueError, TypeError, KeyError, CryptoError):
            raise RecoveryRequired from None

    async def keys(self, generation: int, request: Load | Save) -> Records:
        async with self.pool.acquire() as conn, conn.transaction():
            row = await storage.lock_whatsapp_link(conn, generation)
            if not row or request.revision != row["revision"]:
                raise StaleSession
            if isinstance(request, Load):
                value = await self._read(conn, row["id"], "whatsapp_keys", request.key.model_dump())
                if request.key == DEVICE and not value:
                    raise RecoveryRequired
                return Records(revision=request.revision, value=value)
            for item in request.changes:
                if item.namespace == "device" and (item.ref != DEVICE.ref or not item.value):
                    raise RecoveryRequired
            await self._write(
                conn, row["id"], "whatsapp_keys", [item.model_dump() for item in request.changes]
            )
            revision = await storage.advance_whatsapp_revision(conn, generation, request.revision)
            if revision is None:
                raise StaleSession
            return Records(revision=revision)

    async def context(self, conn, link_id, chat, *, advance=None):
        key = {"namespace": "context", "ref": chat}
        prior = await self._read(conn, link_id, "whatsapp_sync", key)
        if advance is None:
            return prior
        if prior:
            await storage.cancel_whatsapp(conn, prior["version"])
        value = {"version": str(uuid4()), "length": min(160, advance)}
        await self._write(conn, link_id, "whatsapp_sync", [{**key, "value": value}])
        return value

    async def established(self, link_id, chat):
        return (
            await self._read(
                self.pool, link_id, "whatsapp_sync", {"namespace": "established", "ref": chat}
            )
            is True
        )

    async def establish(self, conn, link_id, chat):
        if not await self._read(
            conn, link_id, "whatsapp_sync", {"namespace": "established", "ref": chat}
        ):
            await self._write(
                conn,
                link_id,
                "whatsapp_sync",
                [{"namespace": "established", "ref": chat, "value": True}],
            )

    async def save_progress(self, generation: int, progress: Progress, *, access=None) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            row = await storage.lock_whatsapp_link(conn, generation)
            if not row or (
                access
                and (
                    not access.active
                    or access.generation != generation
                    or self.cipher.decrypt_json(
                        row["binding_enc"], f"whatsapp_links:binding_enc:{row['id']}"
                    )["permission"]
                    != access.permission
                )
            ):
                raise StaleSession
            await self._write(
                conn,
                row["id"],
                "whatsapp_sync",
                [{"namespace": "chat", "ref": progress.chat, "value": progress.model_dump()}],
            )

    async def progress(self, generation: int, chat: str) -> Progress | None:
        async with self.pool.acquire() as conn, conn.transaction():
            row = await storage.lock_whatsapp_link(conn, generation)
            if not row:
                raise StaleSession
            data = await self._read(
                conn, row["id"], "whatsapp_sync", {"namespace": "chat", "ref": chat}
            )
            return Progress.model_validate(data) if data is not None else None

    async def records(self, generation, namespace):
        from uuid import UUID

        after = UUID(int=0)
        while batch := await storage.whatsapp_cursors(self.pool, generation, after):
            for row in batch:
                record = self.cipher.decrypt_json(
                    row["record_enc"], f"whatsapp_sync:record_enc:{row['id']}"
                )
                if record["namespace"] == namespace:
                    yield record
            after = batch[-1]["id"]

    async def cursors(self, generation):
        async for record in self.records(generation, "chat"):
            yield Progress.model_validate(record["value"])
