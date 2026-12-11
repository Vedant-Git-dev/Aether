"""Claims and checkpoints for durable vault work over sealed source records."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil

from .errors import VaultProtocolError
from .schema import b64u_encode

_ADMISSION_LOCK = (0x41455448, 0x4A4F4253)
_MAX_ACTIVE_JOBS = 1000
_PARENT_WAIT_REASONS = ("authorization_exhausted", "bad_scope")


def dispatch_bucket(moment: datetime) -> int:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return ceil(moment.timestamp() / 60)


@dataclass
class JobClaim:
    vault: bytes
    job: bytes
    attempt: bytes
    checkpoint: int

    async def lock(self, conn) -> None:
        if not await conn.fetchval(
            "SELECT true FROM vault_job WHERE vault_id = $1 AND job_id = $2 AND attempt = $3"
            " AND phase = 'running' AND claim_until > clock_timestamp() FOR UPDATE",
            self.vault,
            self.job,
            self.attempt,
        ):
            raise VaultProtocolError("stale_generation")

    async def advance(self, conn, expected: int, *, finished: bool = False) -> None:
        if not await conn.fetchval(
            "UPDATE vault_job SET checkpoint = checkpoint + 1, phase = $5,"
            " updated_at = clock_timestamp() WHERE vault_id = $1 AND job_id = $2 AND attempt = $3"
            " AND checkpoint = $4 AND phase = 'running' AND claim_until > clock_timestamp()"
            " RETURNING true",
            self.vault,
            self.job,
            self.attempt,
            expected,
            "complete" if finished else "running",
        ):
            raise VaultProtocolError("stale_generation")

    async def review(self, conn) -> None:
        await conn.execute(
            "UPDATE vault_job SET phase = 'review', reason = 'delivery_unconfirmed',"
            " updated_at = clock_timestamp() WHERE vault_id = $1 AND job_id = $2 AND attempt = $3"
            " AND phase = 'running'",
            self.vault,
            self.job,
            self.attempt,
        )


async def enqueue(conn, *, vault, job, fingerprint, epoch, manifest, generation) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock($1, $2)", *_ADMISSION_LOCK)
    if await conn.fetchval(
        "SELECT true FROM vault_job WHERE vault_id = $1 AND job_id = $2", vault, job
    ):
        return
    active = await conn.fetchval(
        "SELECT count(*) FROM (SELECT 1 FROM vault_job WHERE vault_id = $1"
        " AND phase IN ('waiting','claimed','running') LIMIT $2) queued",
        vault,
        _MAX_ACTIVE_JOBS,
    )
    if active >= _MAX_ACTIVE_JOBS:
        raise VaultProtocolError("rate_limited")
    parent = await conn.fetchval("SELECT sequence FROM vault_delegate WHERE vault_id = $1", vault)
    await conn.execute(
        "INSERT INTO vault_job (vault_id, job_id, fingerprint, epoch, manifest_digest,"
        " parent_sequence, owner_generation, attempt, phase, claim_until)"
        " VALUES ($1,$2,$3,$4,$5,$6,$7,$2,'waiting',clock_timestamp()) ON CONFLICT DO NOTHING",
        vault,
        job,
        fingerprint,
        epoch,
        manifest,
        parent or 0,
        generation,
    )


async def claim(service, job, fingerprint, attempt) -> JobClaim:
    item = service.installation
    auth = service.authorization
    parent = auth["sequence"] if auth is not None else 0
    async with service._fence(require_delegate=False) as conn:
        await enqueue(
            conn,
            vault=item.vault_id,
            job=job,
            fingerprint=fingerprint,
            epoch=item.epoch,
            manifest=item.digest,
            generation=item.generation,
        )
        row = await conn.fetchrow(
            "UPDATE vault_job SET parent_sequence = greatest(parent_sequence,$7),"
            " owner_generation = $6, attempt = $8, serving_boot = $9, phase = 'claimed', reason = NULL,"
            " claim_until = clock_timestamp() + interval '10 minutes', updated_at = clock_timestamp()"
            " WHERE vault_id = $1 AND job_id = $2 AND fingerprint = $3 AND epoch = $4"
            " AND manifest_digest = $5 AND ((phase = 'waiting'"
            " AND (parent_sequence <> $7 OR NOT coalesce(reason = ANY($10::text[]), false)))"
            " OR (phase IN ('claimed','running')"
            " AND (owner_generation < $6 OR serving_boot IS DISTINCT FROM $9"
            " OR claim_until <= clock_timestamp())))"
            " RETURNING checkpoint",
            item.vault_id,
            job,
            fingerprint,
            item.epoch,
            item.digest,
            item.generation,
            parent,
            attempt,
            service._boot.identity,
            list(_PARENT_WAIT_REASONS),
        )
        if row is None:
            waiting = await conn.fetchval(
                "SELECT reason FROM vault_job WHERE vault_id = $1 AND job_id = $2"
                " AND fingerprint = $3 AND epoch = $4 AND manifest_digest = $5"
                " AND parent_sequence = $6 AND phase = 'waiting' AND reason = ANY($7::text[])",
                item.vault_id,
                job,
                fingerprint,
                item.epoch,
                item.digest,
                parent,
                list(_PARENT_WAIT_REASONS),
            )
            if waiting:
                raise VaultProtocolError(waiting)
            raise VaultProtocolError("conflict")
    return JobClaim(item.vault_id, job, attempt, row["checkpoint"])


async def running(service, job: JobClaim) -> None:
    async with service._fence() as conn:
        if not await conn.fetchval(
            "UPDATE vault_job SET phase = 'running' WHERE vault_id = $1 AND job_id = $2"
            " AND attempt = $3 AND phase = 'claimed' AND claim_until > clock_timestamp() RETURNING true",
            job.vault,
            job.job,
            job.attempt,
        ):
            raise VaultProtocolError("stale_generation")


async def release(pool, job: JobClaim, reason: str) -> None:
    await pool.execute(
        "UPDATE vault_job SET phase = 'waiting', reason = $4, updated_at = clock_timestamp()"
        " WHERE vault_id = $1 AND job_id = $2 AND attempt = $3 AND phase IN ('running','claimed')",
        job.vault,
        job.job,
        job.attempt,
        reason,
    )


async def settle_completed(service, pool) -> None:
    auth = service._require_authorization()
    client = service._delegate
    assert client is not None
    vault = service.installation.vault_id
    sequence = auth["sequence"]
    rows = await pool.fetch(
        "SELECT job_id, fingerprint FROM vault_job WHERE vault_id = $1 AND parent_sequence = $2"
        " AND phase IN ('complete','review') AND NOT delegate_settled ORDER BY updated_at LIMIT 8",
        vault,
        sequence,
    )
    for row in rows:
        service._require_live()
        try:
            receipt = await client.control(
                "finish",
                auth,
                job=b64u_encode(row["job_id"]),
                fingerprint=b64u_encode(row["fingerprint"]),
            )
            if (receipt["grant"], receipt["sequence"]) != (auth["grant"], sequence):
                raise VaultProtocolError("stale_generation")
        except VaultProtocolError as exc:
            if exc.code != "conflict":
                raise
        await pool.execute(
            "UPDATE vault_job SET delegate_settled = true WHERE vault_id = $1"
            " AND parent_sequence = $2 AND job_id = $3 AND phase IN ('complete','review')",
            vault,
            sequence,
            row["job_id"],
        )


async def watch_settlement(runtime, pool) -> None:
    from .runtime import STORAGE_ERRORS

    delay = 30
    while True:
        try:
            await settle_completed(runtime.serving(), pool)
            delay = 30
        except VaultProtocolError as exc:
            delay = (
                min(900, max(delay * 2, exc.retry_after))
                if exc.code == "delegate_unavailable"
                else 30
            )
        except STORAGE_ERRORS:
            delay = 30
        await asyncio.sleep(delay)
