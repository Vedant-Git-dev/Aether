"""Run a one-shot migration from a trusted workstation against disposable databases."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from secrets import token_bytes
from urllib.parse import urlsplit

import asyncpg
import uvicorn
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..authz.audit import verify_entries
from .errors import VaultProtocolError
from .native import NativeKeyHandle
from .native_grant import NativeBootKey
from .operator_migrate import (
    MaintenanceRefused,
    migrate,
    migrate_workspace_disk,
    read_legacy_keys,
)
from .pairing import pins_of, verified_manifest
from .policy import policy
from .schema import b64u_decode, b64u_encode, canonical_bytes, loads_strict, normalize_origin
from .scope import KeyScope, VaultError
from .signing import RequestSigner, verify_es256
from .storage_layout import SPECS
from .store import VaultStore

_REQUEST = "/api/v1/vault/migration-request"
_GRANT = "/api/v1/vault/migration-grant"
_HEADERS = {"Cache-Control": "no-store"}


class CutoverGrant:
    def __init__(self, store, snapshot, origin: str, task: bytes, *, boot=None):
        if snapshot is None or snapshot["state"] != "locked":
            raise MaintenanceRefused("the shadow must be enrolled and locked")
        manifest = verified_manifest(snapshot)
        if manifest["revision"] != 1 or manifest.get("historical_lookups"):
            raise MaintenanceRefused("migration needs a fresh shadow enrollment")
        self.store = store
        self.snapshot = snapshot
        self.origin = normalize_origin(origin)
        self.task = task
        self.boot = boot
        pins = pins_of(snapshot)
        if self.origin == pins["origin"]:
            raise MaintenanceRefused("the maintenance origin must be separate")
        self.phone_public = b64u_decode(pins["phone_pub"], field="phone_pub", length=65)
        self.signer = RequestSigner(ec.generate_private_key(ec.SECP256R1()))
        self.refs = sorted({(spec.cat, spec.ver) for spec in SPECS.values()} | {("operations", 1)})
        active = {
            (item["cat"], item["ver"]) for item in manifest["entries"] if item["status"] == "active"
        }
        if not set(self.refs) <= active:
            raise MaintenanceRefused("the shadow is missing a required migration key version")
        self.body = None
        self.grant = None
        self.installed = False
        self.ready = asyncio.Event()
        self.recipient = NativeBootKey()
        self.deadline = time.monotonic() + policy().grant_ceiling_seconds
        self.wall_deadline = time.time() + policy().grant_ceiling_seconds
        self.timer = asyncio.get_running_loop().call_at(self.deadline, self.recipient.close)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.timer.cancel()
        self.recipient.close()
        self.deadline = 0

    def live(self):
        if (
            time.monotonic() >= self.deadline
            or time.time() >= self.wall_deadline
            or (self.boot and self.boot.lost.is_set())
        ):
            raise MaintenanceRefused("the migration authorization ended")

    def request(self):
        self.live()
        if self.body is not None:
            raise MaintenanceRefused("this migration request has already been issued")
        now = int(time.time())
        boot_id = b64u_encode(token_bytes(16))
        task_id = b64u_encode(self.task)
        self.body = {
            "v": 1,
            "type": "lease_request",
            "vault": b64u_encode(self.snapshot["vault_id"]),
            "device": b64u_encode(self.snapshot["device_id"]),
            "epoch": self.snapshot["epoch"],
            "boot": boot_id,
            "task": task_id,
            "operation": "maintenance",
            "use_case": "vault.migration",
            "request": b64u_encode(token_bytes(16)),
            "nonce": b64u_encode(sha256(canonical_bytes([self.origin, boot_id, task_id])).digest()),
            "iat": now,
            "accept_until": now + policy().accept_window_seconds,
            "ttl": policy().grant_ceiling_seconds,
            "epk": b64u_encode(self.recipient.public),
            "refs": [{"cat": cat, "ver": ver} for cat, ver in self.refs],
            "manifest_digest": b64u_encode(self.snapshot["digest"]),
        }
        self.accept_until = time.monotonic() + policy().accept_window_seconds
        self.timer.cancel()
        self.timer = asyncio.get_running_loop().call_at(self.accept_until, self.recipient.close)
        return self.signer.sign_request(self.body)

    def accept(self, envelope):
        self.live()
        body = self.body
        if body is None or self.grant is not None or time.monotonic() >= self.accept_until:
            raise MaintenanceRefused("there is no pending maintenance request")
        grant = verify_es256(envelope, pinned_public=self.phone_public, expected_type="lease_grant")
        bound = (
            "vault",
            "device",
            "epoch",
            "boot",
            "task",
            "request",
            "nonce",
            "refs",
            "manifest_digest",
        )
        now = time.time()
        if (
            now >= body["accept_until"]
            or any(grant[key] != body[key] for key in bound)
            or grant["request_digest"] != b64u_encode(sha256(canonical_bytes(body)).digest())
            or not body["iat"] - policy().clock_skew_seconds
            <= grant["iat"]
            <= now + policy().clock_skew_seconds
            or grant["exp"] != min(grant["iat"], body["iat"]) + body["ttl"]
            or grant["exp"] <= now
        ):
            raise MaintenanceRefused("the phone grant did not match the pending request")
        self.deadline = min(self.deadline, time.monotonic() + grant["exp"] - now)
        self.wall_deadline = min(self.wall_deadline, grant["exp"])
        self.timer.cancel()
        self.timer = asyncio.get_running_loop().call_at(self.deadline, self.recipient.close)
        self.grant = grant
        self.ready.set()

    async def _fence(self, connection):
        self.live()
        if self.boot is not None:
            await self.boot.check()
        if not await self.store.locked_snapshot(self.snapshot, connection=connection):
            raise MaintenanceRefused("the shadow vault authority changed")
        self.live()

    @asynccontextmanager
    async def scope(self, target, *, write_limit: int):
        self.live()
        if self.grant is None or self.installed:
            raise MaintenanceRefused("a fresh phone grant is required")
        self.installed = True
        vault = self.snapshot["vault_id"]
        async with target.acquire() as connection, connection.transaction():
            await self._fence(connection)
            reservations = {
                (cat, ver): await self.store.reserve_aead(
                    vault_id=vault,
                    cat=cat,
                    ver=ver,
                    count=write_limit,
                    connection=connection,
                )
                for cat, ver in self.refs
            }
            await self._fence(connection)
        self.live()
        slots = self.recipient.open_grant_slots(self.grant)
        self.recipient.close()
        scope = None
        expiry = None
        try:
            handles = {
                ref: NativeKeyHandle(
                    vault_id=vault, cat=ref[0], ver=ref[1], slot=slot, writes=reservations[ref]
                )
                for ref, slot in slots.items()
            }
            scope = KeyScope(
                vault_id=vault,
                task=self.task,
                operation="maintenance",
                handles=handles,
                guard=self.live,
            )
            expiry = asyncio.get_running_loop().call_at(self.deadline, scope.close)
            yield scope
        finally:
            if expiry is not None:
                expiry.cancel()
            if scope is not None:
                scope.close()
            else:
                for slot in slots.values():
                    slot.close()

    async def copy(self, source, target, *, scope, keys, **options):
        async with target.acquire() as connection, connection.transaction():
            await self._fence(connection)
        return await migrate(
            source,
            target,
            scope=scope,
            keys=keys,
            job_id=self.task,
            fence=self._fence,
            **options,
        )

    def app(self):
        async def exchange(request: Request):
            raw = bytearray()
            try:
                async for part in request.stream():
                    if len(raw) + len(part) > 131072:
                        return Response(status_code=413, headers=_HEADERS)
                    raw.extend(part)
                payload = loads_strict(bytes(raw))
                if request.url.path == _REQUEST:
                    if payload != {"task": b64u_encode(self.task)}:
                        return Response(status_code=404, headers=_HEADERS)
                    return JSONResponse(
                        {"signer": b64u_encode(self.signer.public), "request": self.request()},
                        headers=_HEADERS,
                    )
                self.accept(payload)
                return Response(status_code=204, headers=_HEADERS)
            except (VaultProtocolError, MaintenanceRefused, ValueError):
                return Response(status_code=409, headers=_HEADERS)

        return Starlette(
            routes=[Route(path, exchange, methods=["POST"]) for path in (_REQUEST, _GRANT)]
        )


def _rehearsal_dsn(variable: str) -> str:
    dsn = os.environ.get(variable, "")
    if not urlsplit(dsn).path.startswith("/aether_rehearsal_"):
        raise MaintenanceRefused("use dedicated aether_rehearsal_ databases")
    return dsn


async def _run(args):
    source_dsn = _rehearsal_dsn("AETHER_REHEARSAL_SOURCE_DSN")
    target_dsn = _rehearsal_dsn("AETHER_REHEARSAL_SHADOW_DSN")
    if urlsplit(source_dsn).path == urlsplit(target_dsn).path:
        raise MaintenanceRefused("the source and shadow must be distinct")
    task = b64u_decode(args.job, field="job", length=16)
    audit_key = (
        Ed25519PublicKey.from_public_bytes(args.audit_public.read_bytes())
        if args.audit_public
        else None
    )
    audit_signature = args.audit_signature.read_bytes() if args.audit_signature else None
    async with (
        asyncpg.create_pool(source_dsn, min_size=1, max_size=2) as source,
        asyncpg.create_pool(target_dsn, min_size=1, max_size=3) as target,
    ):
        store = VaultStore(target)
        if await store.installation() is None:
            raise MaintenanceRefused("enroll the disposable shadow before migration")
        async with (
            store.serving_boot() as boot,
            CutoverGrant(store, await store.installation(), args.origin, task, boot=boot) as job,
        ):
            server = uvicorn.Server(
                uvicorn.Config(
                    job.app(),
                    host="127.0.0.1",
                    port=args.port,
                    access_log=False,
                    log_level="critical",
                    lifespan="off",
                    proxy_headers=False,
                )
            )
            listener = asyncio.create_task(server.serve())
            consent = asyncio.create_task(job.ready.wait())
            try:
                print(
                    f"Maintenance origin {job.origin}\nSigner fingerprint {job.signer.kid}\nJob {args.job}",
                    flush=True,
                )
                done, _ = await asyncio.wait(
                    [listener, consent],
                    timeout=max(0, job.deadline - time.monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if consent not in done:
                    raise MaintenanceRefused("the workstation did not receive owner consent")
            finally:
                consent.cancel()
                server.should_exit = True
                await asyncio.gather(consent, listener, return_exceptions=True)
            async with job.scope(target, write_limit=args.write_limit) as scope:
                keys = await asyncio.to_thread(
                    read_legacy_keys,
                    scope,
                    active_id=args.active_id,
                    previous_id=args.previous_id,
                    token_id=args.token_id,
                    previous_token_id=args.previous_token_id,
                )
                report = await job.copy(
                    source,
                    target,
                    scope=scope,
                    keys=keys,
                    audit_signer=audit_key,
                    audit_signature=audit_signature,
                    historical_source_complete=args.historical_source_complete,
                )
                if args.workspace:
                    report.tables.append(
                        await migrate_workspace_disk(
                            target,
                            args.workspace,
                            scope=scope,
                            keys=keys,
                            job_id=task,
                            fence=job._fence,
                        )
                    )
            old_chain = verify_entries(await source.fetch("SELECT * FROM audit_log ORDER BY seq"))
            new_chain = verify_entries(await target.fetch("SELECT * FROM audit_log ORDER BY seq"))
            expected = report.for_table("audit_log").rows
            if (
                not old_chain.ok
                or not new_chain.ok
                or old_chain.entries != expected
                or new_chain.entries != expected + bool(expected)
            ):
                raise MaintenanceRefused("the post-copy audit inventory differs")
            print(
                json.dumps(
                    {
                        "tables": asdict(report)["tables"],
                        "source_audit": asdict(old_chain),
                        "shadow_audit": asdict(new_chain),
                    }
                )
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument(
        "--job", required=True, help="Stable base64url-encoded 16-byte rehearsal job ID"
    )
    parser.add_argument("--port", type=int, default=8769)
    parser.add_argument(
        "--write-limit", type=int, required=True, help="AEAD write reservation per category"
    )
    parser.add_argument("--active-id", required=True)
    parser.add_argument("--previous-id")
    parser.add_argument("--token-id")
    parser.add_argument("--previous-token-id")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--audit-public", type=Path)
    parser.add_argument("--audit-signature", type=Path)
    parser.add_argument("--historical-source-complete", action="store_true")
    try:
        asyncio.run(_run(parser.parse_args()))
    except (
        MaintenanceRefused,
        VaultProtocolError,
        VaultError,
        asyncpg.PostgresError,
        OSError,
        ValueError,
    ):
        parser.exit(
            1, "Migration stopped. Check the rehearsal inputs, database state, and phone consent.\n"
        )


if __name__ == "__main__":
    main()
