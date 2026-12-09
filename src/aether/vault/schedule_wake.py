"""Coalesce real scheduled work into one durable wake registration."""

from __future__ import annotations

import asyncio
from secrets import token_bytes
from time import time

from ..providers.store import ProviderStore
from .delegate import binding
from .delegate_state import authorization
from .errors import VaultProtocolError
from .runtime import STORAGE_ERRORS
from .schema import b64u_decode
from .signing import verify_pinned_es256


async def register(runtime, pool) -> None:
    client = runtime.delegate.client
    if client is None:
        return
    service = runtime.serving()
    auth = service._require_authorization()
    vault = service.installation.vault_id
    cases = auth["use_cases"]
    mail_due = None
    if "provider.poll" in cases and await ProviderStore.mail_poll_ready(pool):
        mail_due = (int(time()) // 300 + 1) * 300
    async with pool.acquire() as conn, conn.transaction():
        due = await conn.fetchval(
            "SELECT min(bucket) * 60 FROM ("
            " SELECT min(a.reminder_bucket) AS bucket FROM alerts a LEFT JOIN vault_job j"
            " ON j.vault_id = $1 AND j.job_id = substring(sha256($1 || a.spec_enc),1,16)"
            " WHERE $2 AND a.status = 'active' AND a.reminder_bucket IS NOT NULL"
            " AND (j.phase IS NULL OR j.phase IN ('waiting','claimed','running'))"
            " UNION ALL SELECT min(a.dispatch_bucket) FROM scheduled_actions a LEFT JOIN vault_job j"
            " ON j.vault_id = $1 AND j.job_id = substring(sha256($1 || 'scheduled'::bytea || int8send(a.id)),1,16)"
            " WHERE $3 AND a.status = 'pending' AND a.dispatch_bucket IS NOT NULL"
            " AND (j.phase IS NULL OR j.phase IN ('waiting','claimed','running'))"
            ") candidates",
            vault,
            "scheduler.reminder" in cases,
            "scheduler.local" in cases,
        )
        if mail_due is not None:
            due = mail_due if due is None else min(due, mail_due)
        if "provider.refresh" in cases:
            refresh_due = await ProviderStore.next_refresh(conn)
            if refresh_due is not None:
                due = refresh_due if due is None else min(due, refresh_due)
        if due is not None and due >= auth["exp"]:
            due = None
        state = await conn.fetchrow(
            "SELECT * FROM vault_schedule_wake WHERE vault_id = $1 FOR UPDATE",
            vault,
        )
        if state is None and due is None:
            return
        if state is None or state["due"] != due or state["sequence"] != auth["sequence"]:
            state = await conn.fetchrow(
                "INSERT INTO vault_schedule_wake (vault_id, sequence, revision, nonce, due)"
                " VALUES ($1,$2,1,$3,$4) ON CONFLICT (vault_id) DO UPDATE"
                " SET sequence = excluded.sequence, revision = vault_schedule_wake.revision + 1,"
                " nonce = excluded.nonce, due = excluded.due, registered = false, received = false"
                " RETURNING *",
                vault,
                auth["sequence"],
                token_bytes(32),
                due,
            )
    if state["registered"]:
        return
    receipt = await client.register_wake(
        auth,
        revision=state["revision"],
        due=due,
        nonce=state["nonce"],
    )
    if receipt["sequence"] == auth["sequence"] and receipt["grant"] == auth["grant"]:
        await pool.execute(
            "UPDATE vault_schedule_wake SET registered = true WHERE vault_id = $1 AND revision = $2",
            vault,
            state["revision"],
        )


async def accept_wake(runtime, envelope) -> bool:
    client = runtime.delegate.client
    if client is None:
        raise VaultProtocolError("delegate_setup_required")
    body = verify_pinned_es256(envelope, pinned_public=client.pins.signer)
    fields = {
        "v",
        "type",
        "vault",
        "device",
        "epoch",
        "manifest_digest",
        "grant",
        "sequence",
        "revision",
        "nonce",
    }
    if (
        set(body) != fields
        or body["type"] != "delegate_wake"
        or type(body["v"]) is not int
        or body["v"] != 1
    ):
        raise VaultProtocolError("bad_field")
    for field in ("epoch", "sequence", "revision"):
        if type(body[field]) is not int or not 1 <= body[field] < 2**53:
            raise VaultProtocolError("bad_field")
    vault = b64u_decode(body["vault"], field="vault", length=16)
    nonce = b64u_decode(body["nonce"], field="nonce", length=32)
    pool = runtime.store.pool
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT * FROM vault_delegate WHERE vault_id = $1 FOR SHARE", vault
        )
        if row is None or row["state"] != "active" or row["expires_at"] <= time():
            return False
        expected = binding(authorization(row))
        if any(body[key] != value for key, value in expected.items()):
            return False
        wake = await conn.fetchrow(
            "UPDATE vault_schedule_wake SET received = true WHERE vault_id = $1"
            " AND sequence = $2 AND revision = $3 AND nonce = $4"
            " AND due <= extract(epoch FROM clock_timestamp()) AND NOT received RETURNING *",
            vault,
            body["sequence"],
            body["revision"],
            nonce,
        )
    if wake is not None:
        runtime.wake_scheduled_work()
    return True


async def watch_wake_registration(runtime, pool) -> None:
    while True:
        try:
            await register(runtime, pool)
        except (VaultProtocolError, *STORAGE_ERRORS):
            pass
        await asyncio.sleep(30)
