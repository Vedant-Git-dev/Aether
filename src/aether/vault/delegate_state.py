"""Durable authorization metadata. Key packages are retained by Cloudflare."""

from __future__ import annotations

from hashlib import sha256
from hmac import compare_digest
from time import time

from .delegate import CloudflareDelegate, digest, fingerprint, validate_authorization
from .errors import VaultProtocolError
from .schema import b64u_decode, b64u_encode, canonical_bytes, loads_strict
from .signing import verify_pinned_es256


def covered_work(use_cases: list[str]) -> list[str]:
    choices = (
        ("Private panel work", ("panel.", "provider.panel", "memory.search_index")),
        ("Connected messages and replies", ("ingress.", "chat.", "workspace.")),
        ("Scheduled actions and reminders", ("scheduler.", "alerts.reminder")),
        ("Connected account refresh and mail checks", ("provider.refresh", "provider.poll")),
    )
    return [
        label for label, prefixes in choices if any(item.startswith(prefixes) for item in use_cases)
    ]


def authorization(row) -> dict:
    return {
        "v": 1,
        "vault": b64u_encode(row["vault_id"]),
        "device": b64u_encode(row["device_id"]),
        "grant": b64u_encode(row["grant_id"]),
        "sequence": row["sequence"],
        "epoch": row["epoch"],
        "manifest_digest": b64u_encode(row["manifest_digest"]),
        "exp": row["expires_at"],
        "refs": loads_strict(row["refs"]),
        "use_cases": row["use_cases"],
        "state": row["state"],
    }


class DelegateState:
    def __init__(self, pool, client: CloudflareDelegate | None) -> None:
        self.pool = pool
        self.client = client

    async def get(self, vault: bytes):
        return await self.pool.fetchrow("SELECT * FROM vault_delegate WHERE vault_id = $1", vault)

    async def access_revision(self, vault: bytes) -> str:
        row = await self.get(vault)
        if row is None:
            return "0-setup"
        state = row["state"]
        if state == "active" and row["expires_at"] <= time():
            state = "expired"
        return f"{row['sequence']}-{state}"

    def setup(self) -> dict:
        if self.client is None:
            raise VaultProtocolError("delegate_setup_required")
        pins = self.client.pins
        return {
            "origin": pins.origin,
            "signer": b64u_encode(pins.signer),
            "recipient": b64u_encode(pins.recipient),
        }

    def check_package(self, envelope, installation) -> dict:
        if self.client is None:
            raise VaultProtocolError("delegate_setup_required")
        body = validate_authorization(
            verify_pinned_es256(envelope, pinned_public=installation.phone_public)
        )
        pins = self.client.pins
        if (
            (body["vault"], body["device"], body["epoch"], body["manifest_digest"], body["server"])
            != (
                b64u_encode(installation.vault_id),
                b64u_encode(installation.device_id),
                installation.epoch,
                b64u_encode(installation.digest),
                installation.server_kid,
            )
            or body["audience"] != pins.origin
            or body["delegate_signer"] != fingerprint(pins.signer)
            or body["delegate_recipient"] != fingerprint(pins.recipient)
            or body["exp"] <= time()
            or body["iat"] > time() + 15
            or any(
                installation.entries.get((ref["cat"], ref["ver"])) not in {"active", "read_only"}
                for ref in body["refs"]
            )
        ):
            raise VaultProtocolError("bad_scope")
        return body

    async def prepare(self, item, body, revoke_digest: bytes) -> None:
        grant = b64u_decode(body["grant"], field="grant", length=16)
        certificate = b64u_decode(digest(body), field="certificate", length=32)
        async with self.pool.acquire() as conn, conn.transaction():
            await self._lock(conn, item)
            row = await conn.fetchrow(
                "SELECT * FROM vault_delegate WHERE vault_id = $1 FOR UPDATE", item.vault_id
            )
            if row is not None and body["sequence"] == row["sequence"]:
                if (
                    row["state"] not in {"pending", "active"}
                    or not compare_digest(row["certificate_digest"], certificate)
                    or not compare_digest(row["revoke_digest"], revoke_digest)
                ):
                    raise VaultProtocolError("stale_generation")
                return
            if row is not None and (
                body["sequence"] <= row["sequence"] or row["state"] == "revoking"
            ):
                raise VaultProtocolError("stale_generation")
            await conn.execute(
                "INSERT INTO vault_delegate (vault_id, device_id, grant_id, sequence, epoch,"
                " manifest_digest, certificate_digest, expires_at, task_limit, use_cases, refs,"
                " state, revoke_digest) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,"
                " 'pending',$12) ON CONFLICT (vault_id) DO UPDATE SET"
                " device_id = excluded.device_id, grant_id = excluded.grant_id,"
                " sequence = excluded.sequence, epoch = excluded.epoch,"
                " manifest_digest = excluded.manifest_digest,"
                " certificate_digest = excluded.certificate_digest, expires_at = excluded.expires_at,"
                " task_limit = excluded.task_limit, use_cases = excluded.use_cases,"
                " refs = excluded.refs, state = 'pending', consumed = 0, verified_at = NULL,"
                " revoke_digest = excluded.revoke_digest",
                item.vault_id,
                item.device_id,
                grant,
                body["sequence"],
                item.epoch,
                item.digest,
                certificate,
                body["exp"],
                body["task_limit"],
                body["use_cases"],
                canonical_bytes(body["refs"]).decode(),
                revoke_digest,
            )

    async def confirm(self, item, body, receipt) -> bool:
        if (
            receipt["grant"] != body["grant"]
            or receipt["sequence"] != body["sequence"]
            or receipt["exp"] != body["exp"]
            or receipt["state"] not in {"active", "exhausted"}
        ):
            raise VaultProtocolError("stale_generation")
        async with self.pool.acquire() as conn, conn.transaction():
            await self._lock(conn, item)
            confirmed = await conn.fetchval(
                "UPDATE vault_delegate SET state = 'active', consumed = greatest(consumed,$3),"
                " verified_at = greatest(verified_at,$4) WHERE vault_id = $1 AND sequence = $2"
                " AND state IN ('pending','active') AND expires_at > extract(epoch FROM clock_timestamp())"
                " RETURNING true",
                item.vault_id,
                body["sequence"],
                receipt["used"],
                receipt["server_time"],
            )
            if confirmed:
                await conn.execute(
                    "UPDATE vault_job SET epoch = $2, phase = 'waiting', updated_at = clock_timestamp()"
                    " WHERE vault_id = $1 AND epoch < $2 AND manifest_digest = $3"
                    " AND phase IN ('waiting','claimed','running')",
                    item.vault_id,
                    item.epoch,
                    item.digest,
                )
            return bool(confirmed)

    @staticmethod
    async def _lock(conn, item) -> None:
        if not await conn.fetchval(
            "SELECT true FROM vault_state WHERE vault_id = $1 AND device_id = $2 AND epoch = $3"
            " AND generation = $4 AND digest = $5 AND state = 'available' FOR UPDATE",
            item.vault_id,
            item.device_id,
            item.epoch,
            item.generation,
            item.digest,
        ):
            raise VaultProtocolError("stale_generation")

    async def status(self, row, *, vault: bytes | None = None) -> dict:
        if row is None:
            waiting = await self.waiting(vault) if vault is not None else {}
            return {"state": "setup_required", "server_time": int(time())} | waiting
        body = authorization(row)
        last_verified = row["verified_at"]
        used = row["consumed"]
        state = row["state"]
        if self.client is not None and state in {"pending", "active"}:
            try:
                remote = await self.client.control("status", body)
                if remote["grant"] != body["grant"] or remote["sequence"] != body["sequence"]:
                    raise VaultProtocolError("stale_generation")
                if remote["exp"] != body["exp"] or remote["task_limit"] != row["task_limit"]:
                    raise VaultProtocolError("stale_generation")
                used = max(used, remote["used"])
                last_verified = remote["server_time"]
                if state == "active":
                    state = remote["state"]
                await self.pool.execute(
                    "UPDATE vault_delegate SET consumed = greatest(consumed,$3),"
                    " verified_at = greatest(verified_at,$4)"
                    " WHERE vault_id = $1 AND sequence = $2 AND state IN ('pending','active')",
                    row["vault_id"],
                    row["sequence"],
                    used,
                    last_verified,
                )
            except VaultProtocolError:
                if state == "active":
                    state = "unavailable"
        current = await self.get(row["vault_id"])
        if (
            current is None
            or current["sequence"] != row["sequence"]
            or current["state"] != row["state"]
        ):
            raise VaultProtocolError("stale_generation")
        now = int(time())
        if row["state"] == "active" and row["expires_at"] <= now:
            state = "expired"
        elif state == "active" and row["task_limit"] == used:
            state = "exhausted"
        return {
            "state": state,
            "server_time": now,
            "expires_at": row["expires_at"],
            "remaining": None if row["task_limit"] is None else row["task_limit"] - used,
            "used": used,
            "covered": covered_work(row["use_cases"]),
            "notice_id": fingerprint(row["grant_id"]),
            "last_verified": last_verified,
        } | await self.waiting(row["vault_id"])

    async def waiting(self, vault: bytes) -> dict:
        rows = await self.pool.fetch(
            "SELECT reason, count(*) AS count FROM vault_job WHERE vault_id = $1"
            " AND phase = 'waiting' GROUP BY reason",
            vault,
        )
        labels = {
            "authorization_expired": "Waiting for new vault access",
            "authorization_exhausted": "Waiting for more tasks",
            "delegate_unavailable": "Waiting for Cloudflare",
            "delegate_setup_required": "Waiting for vault setup",
            "bad_scope": "Waiting for permission",
        }
        reasons: dict[str, int] = {}
        for row in rows:
            label = labels.get(row["reason"], "Waiting to resume")
            reasons[label] = reasons.get(label, 0) + row["count"]
        return {"waiting": sum(reasons.values()), "waiting_reasons": sorted(reasons.items())}

    async def cancel_waiting(self, vault: bytes) -> int:
        return await self.pool.fetchval(
            "WITH cancelled AS (UPDATE vault_job SET phase = 'cancelled', reason = 'owner_cancelled',"
            " updated_at = clock_timestamp() WHERE vault_id = $1 AND phase = 'waiting'"
            " RETURNING 1) SELECT count(*) FROM cancelled",
            vault,
        )

    async def stop(
        self,
        vault: bytes,
        sequence: int,
        *,
        code: bytes | None = None,
        cancel_jobs: bool = True,
    ):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.fetchval(
                "SELECT true FROM vault_state WHERE vault_id = $1 FOR UPDATE", vault
            )
            row = await conn.fetchrow(
                "SELECT * FROM vault_delegate WHERE vault_id = $1 AND sequence = $2 FOR UPDATE",
                vault,
                sequence,
            )
            if row is None or (
                code is not None and not compare_digest(row["revoke_digest"], sha256(code).digest())
            ):
                raise VaultProtocolError("unauthorized")
            if row["state"] != "revoked":
                await conn.execute(
                    "UPDATE vault_delegate SET state = 'revoking' WHERE vault_id = $1", vault
                )
            await conn.execute(
                "UPDATE vault_credential_permit SET state = 'cancelled' WHERE vault_id = $1"
                " AND state IN ('pending','active')",
                vault,
            )
            if cancel_jobs:
                await conn.execute(
                    "UPDATE vault_job SET phase = 'cancelled', reason = 'authorization_revoked',"
                    " updated_at = clock_timestamp() WHERE vault_id = $1 AND parent_sequence <= $2"
                    " AND phase IN ('waiting','claimed','running')",
                    vault,
                    sequence,
                )
            return row

    async def settle_stop(self, row) -> bool:
        if self.client is None:
            return False
        body = authorization(row)
        try:
            reply = await self.client.control("revoke", body)
            if (
                reply["state"] != "revoked"
                or reply["grant"] != body["grant"]
                or reply["sequence"] != body["sequence"]
            ):
                return False
        except VaultProtocolError:
            return False
        await self.pool.execute(
            "UPDATE vault_delegate SET state = 'revoked', verified_at = $3"
            " WHERE vault_id = $1 AND sequence = $2 AND state = 'revoking'",
            row["vault_id"],
            row["sequence"],
            reply["server_time"],
        )
        return True

    async def accept_expiry(self, envelope) -> bool:
        if self.client is None:
            raise VaultProtocolError("delegate_setup_required")
        document = verify_pinned_es256(envelope, pinned_public=self.client.pins.signer)
        fields = {
            "v",
            "type",
            "vault",
            "device",
            "epoch",
            "manifest_digest",
            "grant",
            "sequence",
            "exp",
        }
        if (
            set(document) != fields
            or document["type"] != "delegate_expired"
            or type(document["v"]) is not int
            or document["v"] != 1
        ):
            raise VaultProtocolError("bad_field")
        for key in ("epoch", "sequence", "exp"):
            if type(document[key]) is not int or document[key] < 1:
                raise VaultProtocolError("bad_field")
        vault = b64u_decode(document["vault"], field="vault", length=16)
        async with self.pool.acquire() as conn, conn.transaction():
            current = await conn.fetchrow(
                "SELECT * FROM vault_delegate WHERE vault_id = $1 FOR SHARE",
                vault,
            )
            if current is None or current["state"] != "active":
                return False
            expected = authorization(current)
            if any(document[key] != expected[key] for key in fields - {"type"}):
                return False
            if document["exp"] > time():
                raise VaultProtocolError("expired_request")
            await conn.execute(
                "INSERT INTO vault_access_notice (vault_id, grant_id, transition)"
                " VALUES ($1,$2,'expired') ON CONFLICT DO NOTHING",
                vault,
                current["grant_id"],
            )
            return True

    async def inbox(self, vault: bytes) -> list[dict]:
        return [
            dict(item)
            for item in await self.pool.fetch(
                "SELECT transition, extract(epoch FROM created_at)::bigint AS received"
                " FROM vault_access_notice WHERE vault_id = $1 ORDER BY created_at DESC LIMIT 20",
                vault,
            )
        ]

    async def reconcile_notices(self, vault: bytes) -> None:
        await self.pool.execute(
            "INSERT INTO vault_access_notice (vault_id, grant_id, transition)"
            " SELECT vault_id, grant_id, CASE WHEN expires_at <= extract(epoch FROM clock_timestamp())"
            " THEN 'expired' ELSE 'exhausted' END FROM vault_delegate WHERE vault_id = $1"
            " AND state = 'active' AND (expires_at <= extract(epoch FROM clock_timestamp())"
            " OR task_limit = consumed) ON CONFLICT DO NOTHING",
            vault,
        )


async def push_access_notices(pool, send) -> None:
    import asyncio

    import httpx

    while True:
        try:
            async with pool.acquire() as conn, conn.transaction():
                row = await conn.fetchrow(
                    "SELECT d.vault_id, d.grant_id, s.fcm_device_token FROM vault_delegate d"
                    " JOIN vault_state s USING (vault_id) JOIN vault_access_notice n"
                    " ON n.vault_id = d.vault_id AND n.grant_id = d.grant_id"
                    " WHERE d.state = 'active' AND d.epoch = s.epoch AND d.manifest_digest = s.digest"
                    " AND s.fcm_notices AND s.fcm_device_token IS NOT NULL"
                    " AND n.transition = 'expired' AND n.pushed_at IS NULL"
                    " AND n.created_at > clock_timestamp() - interval '1 day'"
                    " LIMIT 1 FOR UPDATE OF n SKIP LOCKED",
                )
                if row is not None:
                    async with asyncio.timeout(5):
                        await send(row["fcm_device_token"], fingerprint(row["grant_id"]))
                    await conn.execute(
                        "UPDATE vault_access_notice SET pushed_at = clock_timestamp()"
                        " WHERE vault_id = $1 AND grant_id = $2 AND transition = 'expired'",
                        row["vault_id"],
                        row["grant_id"],
                    )
        except (httpx.HTTPError, TimeoutError, ValueError):
            pass
        await asyncio.sleep(30)
