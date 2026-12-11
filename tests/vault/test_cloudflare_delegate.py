"""Synthetic phone-to-Worker-to-native exchange against Wrangler's SQLite store."""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import ssl
import subprocess
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, x25519
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from pyhpke import AEADId, CipherSuite, KDFId, KEMId, KEMKey
from test_lease_http import headers, until
from test_lease_http import paired as paired
from test_software_vault import DEVICE_ID, SERVER_PRIVATE_RAW, VAULT_ID

from aether import main
from aether.alerts.spec import REMINDER, AlertSpec
from aether.alerts.store import AlertStore
from aether.authz.audit import AuditLog
from aether.config import BootstrapSettings
from aether.llm.types import Turn
from aether.origin import owner_message
from aether.vault.bot_delivery import sealed_bot_reply
from aether.vault.delegate import CloudflareDelegate, DelegatePins, fingerprint
from aether.vault.discord_ingress import capture_history
from aether.vault.errors import VaultProtocolError
from aether.vault.ingress import Ingress, sealed_destination
from aether.vault.jobs import settle_completed
from aether.vault.keyed_work import TransactionPool
from aether.vault.native import NativeKeyHandle
from aether.vault.native_grant import NativeBootKey
from aether.vault.reminders import ReminderDestinations, run_reminder
from aether.vault.runtime import VaultRuntime
from aether.vault.schema import b64u_decode, b64u_encode, canonical_bytes
from aether.vault.signing import RequestSigner
from aether.vault.telegram_ingress import capture_page

ROOT = Path(__file__).resolve().parents[2]
SECRET = bytes(range(32))
REFS = [{"cat": "operations", "ver": 1}]


def encoded(value, length=16):
    return b64u_encode(bytes([value]) * length)


@pytest.fixture
def delegate_installation(tmp_path):
    wrangler = ROOT / "companion/vault-delegate/node_modules/.bin/wrangler"
    if os.environ.get("AETHER_TEST_CLOUDFLARE") != "1" or not wrangler.exists():
        pytest.skip("set AETHER_TEST_CLOUDFLARE=1 with the local Wrangler package installed")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"https://127.0.0.1:{port}"
    cert = tmp_path / "certificate.pem"
    tls_key = tmp_path / "tls.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-days",
            "1",
            "-keyout",
            str(tls_key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    owner = RequestSigner.from_scalar(b64u_encode(bytes(range(1, 33))))
    server = RequestSigner.from_scalar(b64u_encode(SERVER_PRIVATE_RAW))
    signing = ec.derive_private_key(7, ec.SECP256R1())
    worker = RequestSigner(signing)
    recipient = x25519.X25519PrivateKey.from_private_bytes(bytes(range(32, 64)))
    recipient_public = recipient.public_key().public_bytes_raw()
    pins = DelegatePins.parse(origin, b64u_encode(worker.public), b64u_encode(recipient_public))
    install = {
        "vault": b64u_encode(VAULT_ID),
        "device": b64u_encode(DEVICE_ID),
        "phone": b64u_encode(owner.public),
        "server": b64u_encode(server.public),
        "delegate_signer": b64u_encode(worker.public),
        "delegate_recipient": b64u_encode(recipient_public),
        "audience": pins.origin,
    }
    assets = tmp_path / "worker"
    assets.mkdir()
    shutil.copy(wrangler.parents[2] / "wrangler.toml", assets)
    (assets / "src").symlink_to(wrangler.parents[2] / "src", target_is_directory=True)
    (assets / "node_modules").symlink_to(wrangler.parents[1], target_is_directory=True)
    (assets / ".dev.vars").write_text(
        f"INSTALLATION='{canonical_bytes(install).decode()}'\n"
        f"SIGNER_PRIVATE={b64u_encode(signing.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption()))}\n"
        f"RECIPIENT_PRIVATE={b64u_encode(recipient.private_bytes_raw())}\n"
    )

    child = None
    ssl_context = ssl.create_default_context(cafile=str(cert))

    def stop():
        nonlocal child
        if child is not None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            child = None

    def start():
        nonlocal child
        stop()
        log = tmp_path / "wrangler.log"
        env = os.environ | {
            "WRANGLER_SEND_METRICS": "false",
            "WRANGLER_LOG_PATH": str(tmp_path / "logs"),
            "CLOUDFLARE_LOAD_DEV_VARS_FROM_DOT_ENV": "false",
        }
        with log.open("wb") as stdout:
            child = subprocess.Popen(
                [
                    str(wrangler),
                    "dev",
                    "--config",
                    str(assets / "wrangler.toml"),
                    "--local",
                    "--ip",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--local-protocol",
                    "https",
                    "--https-key-path",
                    str(tls_key),
                    "--https-cert-path",
                    str(cert),
                    "--persist-to",
                    str(tmp_path / "state"),
                ],
                cwd=assets,
                env=env,
                stdout=stdout,
                stderr=subprocess.STDOUT,
            )
        until = time.monotonic() + 15
        with httpx.Client(verify=ssl_context, trust_env=False, timeout=0.5) as http:
            while time.monotonic() < until and child.poll() is None:
                try:
                    if http.get(pins.origin).status_code == 404:
                        return
                except httpx.HTTPError:
                    time.sleep(0.1)
        pytest.fail(log.read_text())

    try:
        start()
        yield pins, owner, server, install, recipient, ssl_context, start
    finally:
        stop()


def package(
    owner,
    install,
    recipient,
    *,
    sequence=1,
    deadline=None,
    limit=1,
    epoch=1,
    manifest_digest=None,
    key=SECRET,
    refs=None,
    use_cases=None,
    keys=None,
    permit=None,
):
    now = int(time.time())
    header = {
        "v": 1,
        "type": "delegate_authorization",
        "vault": install["vault"],
        "device": install["device"],
        "epoch": epoch,
        "manifest_digest": manifest_digest or encoded(11, 32),
        "grant": encoded(20 + sequence),
        "sequence": sequence,
        "audience": install["audience"],
        "server": fingerprint(b64u_decode(install["server"], field="server")),
        "delegate_signer": fingerprint(
            b64u_decode(install["delegate_signer"], field="delegate_signer")
        ),
        "delegate_recipient": fingerprint(recipient.public_key().public_bytes_raw()),
        "iat": now,
        "exp": deadline or now + 120,
        "task_limit": limit,
        "use_cases": use_cases or ["panel.alerts", "panel.tasks"],
        "refs": refs or REFS,
    }
    if permit is not None:
        header.update(permit, type="delegate_permit", task_limit=1)
    suite = CipherSuite.new(KEMId.DHKEM_X25519_HKDF_SHA256, KDFId.HKDF_SHA256, AEADId.AES256_GCM)
    enc, context = suite.create_sender_context(
        KEMKey.from_pyca_cryptography_key(recipient.public_key()), b"aether/v1/delegate-package"
    )
    clear = canonical_bytes(
        {
            "keys": [
                ref | {"key": b64u_encode(keys[ref["cat"], ref["ver"]] if keys else key)}
                for ref in header["refs"]
            ]
        }
    )
    box = {"enc": b64u_encode(enc), "ct": b64u_encode(context.seal(clear, canonical_bytes(header)))}
    return owner._sign(header | {"box": box})


def request(auth, boot, *, ttl=30, tag=30):
    now = int(time.time())
    return {key: auth[key] for key in ("v", "vault", "device", "epoch", "manifest_digest")} | {
        "type": "lease_request",
        "boot": encoded(4),
        "task": encoded(tag),
        "request": encoded(tag + 1),
        "nonce": encoded(tag, 32),
        "iat": now,
        "accept_until": now + 30,
        "ttl": ttl,
        "epk": b64u_encode(boot.public),
        "operation": "panel_read",
        "use_case": "panel.alerts",
        "refs": REFS,
    }


@pytest.mark.asyncio
async def test_sqlite_delegate_opens_native_slots_and_keeps_last_use_after_restart(
    delegate_installation,
):
    pins, owner, server, install, recipient, tls, restart = delegate_installation
    envelope = package(owner, install, recipient)
    auth = envelope["body"]
    boot = NativeBootKey()
    try:
        async with httpx.AsyncClient(verify=tls, trust_env=False) as http:
            delegate = CloudflareDelegate(pins, server, http)
            assert (await delegate.activate(envelope))["used"] == 0

            async def issue(job, *, renew=False):
                return await delegate.issue(
                    request(auth, boot, tag=job),
                    auth,
                    job=encoded(job),
                    job_fingerprint=encoded(job, 32),
                    renew=renew,
                )

            racers = await asyncio.gather(issue(30), issue(40), return_exceptions=True)
            errors = [result for result in racers if isinstance(result, VaultProtocolError)]
            assert [error.code for error in errors] == ["authorization_exhausted"]
            winner = 40 if isinstance(racers[0], VaultProtocolError) else 30
            reply = racers[0 if winner == 30 else 1]
            slots = boot.open_delegate_slots(reply)
            try:
                handle = NativeKeyHandle(
                    vault_id=VAULT_ID,
                    cat="operations",
                    ver=1,
                    slot=slots["operations", 1],
                )
                import reference_wire

                assert handle.token("test", b"data") == reference_wire.token_value(
                    SECRET, VAULT_ID, "operations", 1, "test", b"data"
                )
            finally:
                for slot in slots.values():
                    slot.close()
            assert (await delegate.activate(envelope))["used"] == 1
            with pytest.raises(VaultProtocolError, match="bad_scope"):
                await delegate.issue(
                    request(auth, boot) | {"refs": [{"cat": "operations", "ver": 2}]},
                    auth,
                    job=encoded(88),
                    job_fingerprint=encoded(88, 32),
                    renew=False,
                )
        await asyncio.to_thread(restart)
        async with httpx.AsyncClient(verify=tls, trust_env=False) as http:
            delegate = CloudflareDelegate(pins, server, http)
            status = await delegate.control("status", auth)
            assert (status["state"], status["used"]) == ("exhausted", 1)
            await issue(winner, renew=True)
            await issue(winner)
            await delegate.control(
                "finish", auth, job=encoded(winner), fingerprint=encoded(winner, 32)
            )
            with pytest.raises(VaultProtocolError, match="conflict"):
                await issue(winner, renew=True)
            assert (await delegate.control("revoke", auth))["state"] == "revoked"
            with pytest.raises(VaultProtocolError, match="authorization_revoked"):
                await issue(winner)
            with pytest.raises(VaultProtocolError, match="stale_generation"):
                await delegate.activate(envelope)
    finally:
        boot.close()


@pytest.mark.integration
async def test_production_alerts_uses_worker_and_rejects_all_phone_callbacks(
    delegate_installation,
    paired,
    monkeypatch,
):
    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    row = await store.installation()
    envelope = package(
        owner,
        install,
        recipient,
        limit=2,
        epoch=row["epoch"],
        manifest_digest=b64u_encode(row["digest"]),
        key=phone.category_keys["operations", 1],
    )
    http_client = httpx.AsyncClient

    def with_loopback_certificate(*args, **kwargs):
        if kwargs.get("timeout") == 2:
            kwargs["verify"] = tls
        return http_client(*args, **kwargs)

    monkeypatch.setattr(main.httpx, "AsyncClient", with_loopback_certificate)
    app = main.create_app(
        BootstrapSettings(
            database_url=os.environ["AETHER_TEST_DATABASE_URL"],
            vault_request_signing_key=b64u_encode(SERVER_PRIVATE_RAW),
            vault_delegate_origin=pins.origin,
            vault_delegate_signer=b64u_encode(pins.signer),
            vault_delegate_recipient=b64u_encode(pins.recipient),
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        http_client(
            transport=transport, base_url=phone.origin, headers=headers(b"p" * 32)
        ) as panel,
        http_client(
            transport=transport, base_url=phone.origin, headers=headers(b"d" * 32)
        ) as device,
        http_client(verify=tls, trust_env=False) as worker_http,
    ):
        runtime = app.state.vault_runtime
        await until(runtime.serving)
        assert (await panel.get("/api/alerts")).json()["code"] == "delegate_setup_required"
        from aether.vault.jobs import enqueue

        waiting_job = b"waiting-test-job"
        async with store.pool.acquire() as conn, conn.transaction():
            await enqueue(
                conn,
                vault=row["vault_id"],
                job=waiting_job,
                fingerprint=sha256(waiting_job).digest(),
                epoch=row["epoch"],
                manifest=row["digest"],
                generation=row["generation"],
            )
        setup = (await panel.get("/api/v1/vault/delegate/status")).json()
        assert setup["waiting"] == 1 and setup["state"] == "setup_required"
        cancel_url = "/api/v1/vault/delegate/cancel-waiting"
        assert (
            await panel.post(cancel_url, headers={"Origin": "https://other.example"})
        ).status_code == 401
        assert (await panel.post(cancel_url, headers={"Origin": phone.origin})).json() == {
            "cancelled": 1
        }
        assert (await panel.post(cancel_url, headers={"Origin": phone.origin})).json() == {
            "cancelled": 0
        }
        response = await device.post(
            "/api/v1/vault/delegate/prepare",
            json={"authorization": envelope},
        )
        assert response.status_code == 200, response.text
        delegate = CloudflareDelegate(pins, signer, worker_http)
        await delegate.activate(envelope)
        response = await device.post("/api/v1/vault/delegate/confirm")
        assert response.status_code == 200, response.text

        service = runtime.serving()
        assert all(
            not hasattr(service, name) for name in ("pending_batch", "_send_wake", "callback")
        )
        await store.revoke_session(sha256(b"d" * 32).digest())
        response = await panel.get("/api/alerts")
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["alerts"] == []
        status = await panel.get("/api/v1/vault/delegate/status")
        assert status.json()["remaining"] == 1
        assert status.json()["waiting"] == 0
        assert (
            await store.pool.fetchval("SELECT phase FROM vault_job WHERE job_id = $1", waiting_job)
            == "cancelled"
        )
        for path in ("grant", "deny", "lease-callbacks", "migration-grant", "rotation"):
            result = await device.post("/api/v1/vault/" + path, json=envelope)
            assert result.status_code == 410
        assert (await device.get("/api/v1/vault/pending")).status_code == 410
        async with store.pool.acquire() as conn, conn.transaction():
            await enqueue(
                conn,
                vault=row["vault_id"],
                job=b"after-authorize!",
                fingerprint=sha256(b"queued before lock").digest(),
                epoch=row["epoch"],
                manifest=row["digest"],
                generation=row["generation"],
            )
        for path in ("revoke", "stop"):
            retired = await panel.post(
                f"/api/v1/vault/delegate/{path}", headers={"Origin": phone.origin}
            )
            assert retired.status_code in {404, 405}
        challenge = await device.post(
            "/api/v1/vault/challenge",
            json={
                "vault": b64u_encode(row["vault_id"]),
                "device": b64u_encode(row["device_id"]),
                "purpose": "control",
            },
        )
        from test_pairing_http import common, signed

        lock = signed(
            phone,
            common(
                phone,
                "control",
                epoch=row["epoch"],
                op="lock",
                next_epoch=row["epoch"] + 1,
                challenge=challenge.json()["challenge"],
                iat=int(time.time()),
            ),
        )
        response = await device.post("/api/v1/vault/control", json=lock)
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "locked"
        assert (await panel.get("/api/alerts")).status_code in {401, 423, 503}
        assert (
            await store.pool.fetchval(
                "SELECT phase FROM vault_job WHERE job_id = $1", b"after-authorize!"
            )
            == "cancelled"
        )
        async with asyncio.timeout(8):
            while (remote := await delegate.control("status", envelope["body"]))[
                "state"
            ] != "revoked":
                await asyncio.sleep(0.05)
        assert remote["used"] == 1


@pytest.mark.integration
@pytest.mark.parametrize("interruption", ["restart", "revoke", "parent_expiry"])
async def test_expired_step_rolls_back_and_durable_job_resumes_once(
    delegate_installation,
    paired,
    interruption,
):
    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    row = await store.installation()
    arguments = {
        "epoch": row["epoch"],
        "manifest_digest": b64u_encode(row["digest"]),
        "key": phone.category_keys["operations", 1],
    }
    parent_deadline = int(time.time()) + 7 if interruption == "parent_expiry" else None
    envelope = package(owner, install, recipient, deadline=parent_deadline, **arguments)
    job = bytes([10]) * 16
    settings = {
        "operation": "panel_read",
        "use_case": "panel.alerts",
        "refs": [("operations", 1)],
        "writes": {("operations", 1): 4},
        "job_id": job,
        "job_fingerprint": sha256(b"synthetic durable job").digest(),
    }
    first_step_committed = asyncio.Event()

    async def run(service, *, interrupt: bool, another_job: bytes | None = None):
        params = settings
        if another_job is not None:
            params = settings | {
                "job_id": another_job,
                "job_fingerprint": sha256(another_job).digest(),
            }
        async with service.work(**params, ttl=3 if interrupt else 30) as work:
            for step in range(work.job.checkpoint, 3):
                async with work.transaction() as conn:
                    audit = AuditLog.scoped(TransactionPool(conn), work.scope, ver=1)
                    await audit.append(
                        actor="test",
                        tool_name="checkpoint",
                        decision="allow",
                        params={"step": step},
                    )
                    await work.job.advance(conn, step, finished=step == 2)
                    if step == 1 and interrupt:
                        first_step_committed.set()
                        # This transaction includes the provisional effect and its checkpoint.
                        await asyncio.Future()

    async with httpx.AsyncClient(verify=tls, trust_env=False) as http:
        delegate = CloudflareDelegate(pins, signer, http)
        async with VaultRuntime(store, signer, delegate=delegate) as runtime:
            service = await until(runtime.serving)
            await runtime.prepare_delegate(service, envelope)
            await delegate.activate(envelope)
            await runtime.confirm_delegate(runtime.serving())
            await store.revoke_session(sha256(b"d" * 32).digest())
            # Suppress early renewal, so the real three-second task deadline
            # fires deterministically while the second transaction is open.
            service = runtime.serving()
            real_renew = service._renew

            async def unavailable(*args):
                raise VaultProtocolError("delegate_unavailable")

            service._renew = unavailable
            task = asyncio.create_task(run(service, interrupt=True))
            await asyncio.wait_for(first_step_committed.wait(), 3)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 6)
            service._renew = real_renew
            assert not service._tickets
            assert await store.pool.fetchval("SELECT count(*) FROM audit_log") == 1
            checkpoint = await store.pool.fetchrow(
                "SELECT checkpoint, phase FROM vault_job WHERE job_id = $1",
                job,
            )
            assert tuple(checkpoint) == (1, "waiting")
            if interruption == "revoke":
                item = service.installation
                assert await runtime.apply_verified_control(
                    vault_id=item.vault_id,
                    epoch=item.epoch,
                    generation=item.generation,
                    state="locked",
                )
                locked = await store.installation()
                async with asyncio.timeout(8):
                    while (await runtime.delegate.get(item.vault_id))["state"] != "revoked":
                        await asyncio.sleep(0.05)
                assert await runtime.apply_verified_control(
                    vault_id=item.vault_id,
                    epoch=locked["epoch"],
                    generation=locked["generation"],
                    state="available",
                )
                arguments["epoch"] = locked["epoch"] + 1
            else:
                await store.pool.execute(
                    "UPDATE vault_job SET phase = 'running', claim_until = now() + interval '10 minutes'"
                    " WHERE job_id = $1",
                    job,
                )
        async with VaultRuntime(store, signer, delegate=delegate) as runtime:
            service = await until(runtime.serving)

            async def replace(sequence, use_cases):
                grant = package(
                    owner, install, recipient, sequence=sequence, use_cases=use_cases, **arguments
                )
                await runtime.prepare_delegate(runtime.serving(), grant)
                await delegate.activate(grant)
                await runtime.confirm_delegate(runtime.serving())
                return grant

            if interruption == "revoke":
                replacement = await replace(2, ["panel.alerts"])
                with pytest.raises(VaultProtocolError, match="conflict"):
                    await run(runtime.serving(), interrupt=False)
                assert await store.pool.fetchval("SELECT count(*) FROM audit_log") == 1
                assert (await delegate.control("status", replacement["body"]))["used"] == 0
                assert (
                    await store.pool.fetchval("SELECT phase FROM vault_job WHERE job_id = $1", job)
                    == "cancelled"
                )
            else:
                if interruption == "restart":
                    blocked = bytes([11]) * 16
                    with pytest.raises(VaultProtocolError, match="authorization_exhausted"):
                        await run(service, interrupt=False, another_job=blocked)
                    assert tuple(
                        await store.pool.fetchrow(
                            "SELECT phase, reason, checkpoint FROM vault_job WHERE job_id = $1",
                            blocked,
                        )
                    ) == ("waiting", "authorization_exhausted", 0)
                if parent_deadline is not None:
                    await asyncio.sleep(max(0, parent_deadline - time.time()) + 0.05)
                    with pytest.raises(VaultProtocolError, match="authorization_expired"):
                        await run(service, interrupt=False)
                    narrow = await replace(2, ["panel.tasks"])
                    with pytest.raises(VaultProtocolError, match="bad_scope"):
                        await run(runtime.serving(), interrupt=False)
                    assert (await delegate.control("status", narrow["body"]))["used"] == 0
                    assert await store.pool.fetchval("SELECT count(*) FROM audit_log") == 1
                    assert (
                        await store.pool.fetchval(
                            "SELECT phase FROM vault_job WHERE job_id = $1", job
                        )
                        == "waiting"
                    )
                    envelope = await replace(3, ["panel.alerts"])
                    service = runtime.serving()
                await run(service, interrupt=False)
                assert await store.pool.fetchval("SELECT count(*) FROM audit_log") == 3
                assert (await delegate.control("status", envelope["body"]))["used"] == 1
                assert (
                    await store.pool.fetchval("SELECT phase FROM vault_job WHERE job_id = $1", job)
                    == "complete"
                )
                await settle_completed(service, store.pool)
                assert await store.pool.fetchval(
                    "SELECT delegate_settled FROM vault_job WHERE job_id = $1", job
                )
                if interruption == "restart":
                    replacement = await replace(2, ["panel.alerts"])
                    await run(runtime.serving(), interrupt=False, another_job=blocked)
                    assert await store.pool.fetchval("SELECT count(*) FROM audit_log") == 6
                    assert (await delegate.control("status", replacement["body"]))["used"] == 1


@pytest.mark.integration
async def test_idle_expiry_has_one_inbox_notice_without_a_phone_or_panel(
    delegate_installation,
    paired,
):
    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    row = await store.installation()
    envelope = package(
        owner,
        install,
        recipient,
        deadline=int(time.time()) + 4,
        epoch=row["epoch"],
        manifest_digest=b64u_encode(row["digest"]),
        key=phone.category_keys["operations", 1],
    )
    async with httpx.AsyncClient(verify=tls, trust_env=False) as http:
        delegate = CloudflareDelegate(pins, signer, http)
        async with VaultRuntime(store, signer, delegate=delegate) as runtime:
            await runtime.prepare_delegate(
                await until(runtime.serving),
                envelope,
            )
            await delegate.activate(envelope)
            await runtime.confirm_delegate(runtime.serving())
            for token in (b"d" * 32, b"p" * 32):
                await store.revoke_session(sha256(token).digest())

            async with asyncio.timeout(8):
                while not await store.pool.fetchval("SELECT count(*) FROM vault_access_notice"):
                    await asyncio.sleep(0.1)

            callback = RequestSigner(ec.derive_private_key(7, ec.SECP256R1()))
            doc = {
                key: envelope["body"][key]
                for key in (
                    "v",
                    "vault",
                    "device",
                    "epoch",
                    "manifest_digest",
                    "grant",
                    "sequence",
                    "exp",
                )
            } | {"type": "delegate_expired"}
            for _ in range(2):
                assert await runtime.delegate.accept_expiry(callback._sign(doc))
            assert await store.pool.fetchval("SELECT count(*) FROM vault_access_notice") == 1
            assert (await delegate.control("status", envelope["body"]))["used"] == 0
            assert (await delegate.control("status", envelope["body"]))["state"] == "expired"


@pytest.mark.integration
@pytest.mark.parametrize("lost_reply", [False, True])
async def test_reminder_uses_configured_destination_and_records_receipt_or_review(
    delegate_installation,
    paired,
    tmp_path,
    monkeypatch,
    lost_reply,
):
    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    row = await store.installation()
    envelope = package(
        owner,
        install,
        recipient,
        limit=2,
        epoch=row["epoch"],
        manifest_digest=b64u_encode(row["digest"]),
        keys=phone.category_keys,
        refs=[{"cat": "credentials", "ver": 1}, *REFS],
        use_cases=["panel.alerts", "scheduler.reminder"],
    )
    config = tmp_path / "synthetic.yaml"
    config.write_text("messaging:\n  telegram:\n    enabled: true\n")
    sent = []

    class LocalTelegram:
        def __init__(self, token):
            assert token == "synthetic"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def send_message(self, *, chat_id, text):
            sent.append((chat_id, text))
            if lost_reply:
                raise TimeoutError()
            return SimpleNamespace(message_id=321)

    monkeypatch.setattr("aether.vault.reminders.Bot", LocalTelegram)
    destinations = ReminderDestinations(
        {"telegram": {123}, "discord": set()}, {"telegram": "synthetic", "discord": ""}
    )
    async with httpx.AsyncClient(verify=tls, trust_env=False) as http:
        delegate = CloudflareDelegate(pins, signer, http)
        async with VaultRuntime(store, signer, delegate=delegate) as runtime:
            await runtime.prepare_delegate(
                await until(runtime.serving),
                envelope,
            )
            await delegate.activate(envelope)
            await runtime.confirm_delegate(runtime.serving())
            service = runtime.serving()
            async with (
                service.work(
                    operation="panel_read",
                    use_case="panel.alerts",
                    refs=[("operations", 1)],
                    ttl=30,
                    writes={("operations", 1): 4},
                ) as work,
                work.transaction() as conn,
            ):
                tx = TransactionPool(conn)
                alerts = AlertStore.scoped(tx, work.scope, AuditLog.scoped(tx, work.scope))
                alert = await alerts.create(
                    spec=AlertSpec(
                        title="Synthetic reminder",
                        kind=REMINDER,
                        channel="telegram",
                        remind_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                    ),
                    origin=owner_message(),
                )
            for token in (b"d" * 32, b"p" * 32):
                await store.revoke_session(sha256(token).digest())
            source = await store.pool.fetchrow(
                "SELECT id, channel, spec_enc FROM alerts WHERE id = $1",
                alert.id,
            )
            await run_reminder(service, source, destinations, str(config))
            with pytest.raises(VaultProtocolError, match="conflict"):
                await run_reminder(service, source, destinations, str(config))
            assert sent == [(123, "Reminder: Synthetic reminder")]
            status = await store.pool.fetchrow("SELECT status, message_id_enc FROM deliveries")
            assert status["status"] == ("abandoned" if lost_reply else "sent")
            assert bool(status["message_id_enc"]) == (not lost_reply)
            assert (await delegate.control("status", envelope["body"]))["used"] == 2


@pytest.mark.integration
@pytest.mark.parametrize("source", ["telegram", "discord"])
async def test_authenticated_event_replays_from_the_sealed_queue_after_restart(
    delegate_installation, paired, tmp_path, monkeypatch, source
):
    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    row = await store.installation()
    envelope = package(
        owner,
        install,
        recipient,
        epoch=row["epoch"],
        manifest_digest=b64u_encode(row["digest"]),
        keys=phone.category_keys,
        refs=[{"cat": cat, "ver": 1} for cat in ("credentials", "ingress", "memory", "operations")],
        use_cases=["ingress.reply"],
    )
    config = tmp_path / "synthetic.yaml"
    config.write_text("llm:\n  model: gemini-2.5-flash\n")
    sent = []

    async def local_model(_settings, _llm, text, *_args):
        assert text == "Sealed DM"
        return Turn(text="One reply")

    async def local_transport(self, platform, token, owner_id, text, *, nonce):
        assert len(nonce) == 24
        sent.append((platform, token, owner_id, text))
        return "confirmed-message"

    monkeypatch.setattr("aether.vault.chat_reply._reply", local_model)
    monkeypatch.setattr(ReminderDestinations, "send", local_transport)
    monkeypatch.setattr(ReminderDestinations, "show_typing", lambda *_: asyncio.sleep(0))
    destinations = ReminderDestinations(
        {"telegram": {42}, "discord": {42}},
        {"telegram": "synthetic", "discord": "synthetic"},
    )

    def queue():
        return Ingress(
            store.pool,
            quota_bytes=1024 * 1024,
            apply=sealed_destination(str(config)),
            reply=sealed_bot_reply(destinations, str(config)),
        )

    async def capture(ingress):
        sender = SimpleNamespace(id=42, bot=False, is_bot=False, username="test", name="test")
        if source == "telegram":
            message = SimpleNamespace(
                chat=SimpleNamespace(id=42, type="private"),
                message_id=123,
                text="Sealed DM",
                effective_attachment=None,
                api_kwargs={},
                date=None,
                from_user=sender,
            )

            async def updates(**_kwargs):
                return [SimpleNamespace(update_id=123, message=message, effective_user=sender)]

            assert (
                await capture_page(
                    SimpleNamespace(get_updates=updates, id=7),
                    ingress,
                    frozenset({42}),
                    b"synthetic-receipt",
                    None,
                )
                == 124
            )
        else:

            async def history(*, after=None, **_kwargs):
                if after is None:
                    yield SimpleNamespace(
                        id=123,
                        content="Sealed DM",
                        author=sender,
                        attachments=[],
                        created_at=None,
                    )

            assert (
                await capture_history(
                    SimpleNamespace(id=500, history=history),
                    ingress,
                    sender.id,
                    b"synthetic-receipt",
                )
            ).id == 123

    async with httpx.AsyncClient(verify=tls, trust_env=False) as http:
        delegate = CloudflareDelegate(pins, signer, http)
        async with VaultRuntime(store, signer, delegate=delegate) as runtime:
            await runtime.prepare_delegate(await until(runtime.serving), envelope)
            await delegate.activate(envelope)
            await runtime.confirm_delegate(runtime.serving())
            for token in (b"d" * 32, b"p" * 32):
                await store.revoke_session(sha256(token).digest())
            await capture(queue())
            assert sent == []
        async with VaultRuntime(store, signer, delegate=delegate) as runtime:
            service = await until(runtime.serving)
            ingress = queue()
            assert await ingress.drain_pending(service) == "drained"
            await capture(ingress)
            assert await ingress.drain_pending(service) == "absent"
            assert sent == [(source, "synthetic", 42, "One reply")]
            assert await store.pool.fetchval("SELECT count(*) FROM events") == 1
            assert await store.pool.fetchval("SELECT status FROM deliveries") == "sent"
            assert (await delegate.control("status", envelope["body"]))["used"] == 1


@pytest.mark.parametrize(
    ("repeat", "previous", "resumed", "next_at"),
    [
        (
            "daily",
            "2026-03-07T07:30:00+00:00",
            "2026-03-07T07:31:00+00:00",
            "2026-03-08T07:30:00+00:00",
        ),
        (
            "daily",
            "2026-03-08T07:30:00+00:00",
            "2026-03-08T07:31:00+00:00",
            "2026-03-09T06:30:00+00:00",
        ),
        (
            "weekly",
            "2026-03-07T07:30:00+00:00",
            "2026-03-20T12:00:00+00:00",
            "2026-03-21T06:30:00+00:00",
        ),
    ],
)
def test_reminder_retains_local_time_and_coalesces_missed_occurrences(
    repeat, previous, resumed, next_at
):
    from aether.alerts.spec import next_reminder

    spec = AlertSpec(
        title="Recurring test reminder",
        kind=REMINDER,
        remind_at=previous,
        repeat=repeat,
        repeat_zone="America/New_York",
        repeat_time="02:30:00",
    )
    assert next_reminder(spec, datetime.fromisoformat(resumed)).remind_at == next_at


@pytest.mark.integration
async def test_existing_cloudflare_grant_saves_and_removes_credentials(
    delegate_installation, paired, monkeypatch
):
    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    http_client = httpx.AsyncClient

    def with_loopback_certificate(*args, **kwargs):
        if kwargs.get("timeout") == 2:
            kwargs["verify"] = tls
        return http_client(*args, **kwargs)

    async def valid_credential(*_args):
        return None

    monkeypatch.setattr(main.httpx, "AsyncClient", with_loopback_certificate)
    monkeypatch.setattr("aether.vault.keyed_work.probe_credential", valid_credential)
    app = main.create_app(
        BootstrapSettings(
            database_url=os.environ["AETHER_TEST_DATABASE_URL"],
            vault_request_signing_key=b64u_encode(SERVER_PRIVATE_RAW),
            vault_delegate_origin=pins.origin,
            vault_delegate_signer=b64u_encode(pins.signer),
            vault_delegate_recipient=b64u_encode(pins.recipient),
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        http_client(
            transport=transport, base_url=phone.origin, headers=headers(b"p" * 32)
        ) as panel,
        http_client(
            transport=transport, base_url=phone.origin, headers=headers(b"d" * 32)
        ) as device,
        http_client(verify=tls, trust_env=False) as worker_http,
    ):
        runtime = app.state.vault_runtime
        service = await until(runtime.serving)
        row = await store.installation()
        envelope = package(
            owner,
            install,
            recipient,
            epoch=row["epoch"],
            manifest_digest=b64u_encode(row["digest"]),
            refs=[{"cat": "credentials", "ver": 1}, *REFS],
            keys=phone.category_keys,
            use_cases=["provider.panel_write"],
            limit=2,
        )
        delegate = CloudflareDelegate(pins, signer, worker_http)
        await runtime.prepare_delegate(service, envelope)
        await delegate.activate(envelope)
        await runtime.confirm_delegate(runtime.serving())

        path = "/api/settings/credentials/GEMINI_API_KEY"
        secret = {"value": "synthetic-test-key-for-cloudflare"}
        answer = await panel.put(path, json=secret)
        assert answer.status_code == 200, answer.text
        assert secret["value"] not in answer.text
        sealed = await store.pool.fetchval(
            "SELECT value_enc FROM app_secrets WHERE name = 'GEMINI_API_KEY'"
        )
        assert sealed and secret["value"].encode() not in sealed
        assert (await device.get("/api/v1/vault/delegate/permit")).status_code == 428

        await store.revoke_session(sha256(b"d" * 32).digest())
        removed = await panel.delete(path)
        assert removed.status_code == 200, removed.text
        assert await store.pool.fetchval("SELECT count(*) FROM app_secrets") == 0

        exhausted = await panel.put(path, json=secret)
        assert (exhausted.status_code, exhausted.json()) == (
            423,
            {"code": "authorization_exhausted"},
        )

        await store.revoke_session(sha256(b"p" * 32).digest())
        assert (await panel.put(path, json=secret)).status_code == 401
        assert await store.pool.fetchval("SELECT count(*) FROM app_secrets") == 0


@pytest.mark.integration
async def test_rotation_rewrites_media_with_exact_cloudflare_permit(
    delegate_installation, paired, monkeypatch
):
    from fake_vault import FakeVault
    from test_pairing_http import rotation_manifest

    from aether.config import MediaConfig
    from aether.media.store import MediaStore

    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    manifest, next_key = rotation_manifest(phone, "media")
    old, new = ("media", 1), ("media", 2)
    keys = {old: phone.category_keys[old], new: next_key}
    fake = FakeVault(vault_id=phone.vault_id, keys=keys)
    async with fake.acquire(b"m" * 16, "panel_read", [old]) as scope:
        media = MediaStore.scoped(store.pool, scope, MediaConfig())
        saved = await media.put(
            b"synthetic rotated object", filename="rotation.txt", origin="telegram"
        )
    http_client = httpx.AsyncClient

    def with_loopback_certificate(*args, **kwargs):
        if kwargs.get("timeout") == 2:
            kwargs["verify"] = tls
        return http_client(*args, **kwargs)

    monkeypatch.setattr(main.httpx, "AsyncClient", with_loopback_certificate)
    app = main.create_app(
        BootstrapSettings(
            database_url=os.environ["AETHER_TEST_DATABASE_URL"],
            vault_request_signing_key=b64u_encode(SERVER_PRIVATE_RAW),
            vault_delegate_origin=pins.origin,
            vault_delegate_signer=b64u_encode(pins.signer),
            vault_delegate_recipient=b64u_encode(pins.recipient),
        )
    )
    path = "/api/v1/vault/delegate/rotation"
    async with (
        app.router.lifespan_context(app),
        http_client(
            transport=httpx.ASGITransport(app=app),
            base_url=phone.origin,
            headers=headers(b"d" * 32),
        ) as device,
        http_client(verify=tls, trust_env=False) as worker_http,
    ):
        await until(app.state.vault_runtime.serving)
        prepared = await device.post(path, json={"manifest": manifest})
        assert prepared.status_code == 200, prepared.text
        challenge = prepared.json()["challenge"]
        delegate = CloudflareDelegate(pins, signer, worker_http)
        envelope = package(owner, install, recipient, permit=challenge, keys=keys)
        commit = {"manifest": manifest, "authorization": envelope}
        assert (await device.post(path, json=commit)).status_code == 409
        # Nothing was issued for the signed challenge until Cloudflare installed its package.
        assert await store.pool.fetchval("SELECT state FROM vault_rotation") == "prepared"
        challenge = (await device.post(path, json={"manifest": manifest})).json()["challenge"]
        envelope = package(owner, install, recipient, permit=challenge, keys=keys)
        assert (await delegate.activate(envelope, permit=True))["state"] == "active"
        assert (
            await device.post(path, json={"manifest": manifest, "grant": envelope})
        ).status_code == 400
        commit = {"manifest": manifest, "authorization": envelope}
        response = await device.post(path, json=commit)
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "committed"
        assert (await device.post(path, json=commit)).json() == response.json()
        assert (await delegate.control("permit_status", challenge))["state"] == "revoked"
        assert await store.pool.fetchval("SELECT count(*) FROM vault_delegate") == 0
    async with fake.acquire(b"m" * 16, "panel_read", [new]) as scope:
        media = MediaStore.scoped(store.pool, scope, MediaConfig(), ver=2)
        assert (await media.get(saved.media_id)).data == b"synthetic rotated object"


@pytest.mark.integration
async def test_oauth_return_requires_an_exact_owner_permit(
    delegate_installation, paired, monkeypatch
):
    from urllib.parse import parse_qs, urlsplit

    from fake_vault import FakeVault

    from aether.providers.oauth import OAuthEngine
    from aether.secret_store import SecretStore

    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    row = await store.installation()
    refs = [{"cat": "credentials", "ver": 1}, *REFS]
    auth = package(
        owner,
        install,
        recipient,
        epoch=row["epoch"],
        manifest_digest=b64u_encode(row["digest"]),
        keys=phone.category_keys,
        refs=refs,
        use_cases=["provider.panel_write"],
    )
    fake = FakeVault(vault_id=phone.vault_id, keys=phone.category_keys)
    async with fake.acquire(b"o" * 16, "credential_write", [("credentials", 1)]) as scope:
        secrets = SecretStore.scoped(store.pool, scope, ver=1)
        await secrets.set("GOOGLE_CLIENT_ID", "synthetic-client")
        await secrets.set("GOOGLE_CLIENT_SECRET", "synthetic-client-secret")
    exchanges = []

    async def token_post(_self, _endpoint, form):
        exchanges.append(form["code"])
        return {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh"}

    async def identity(*_args):
        return "synthetic-id", "Synthetic account"

    http_client = httpx.AsyncClient

    def with_loopback_certificate(*args, **kwargs):
        if kwargs.get("timeout") == 2:
            kwargs["verify"] = tls
        return http_client(*args, **kwargs)

    monkeypatch.setattr(main.httpx, "AsyncClient", with_loopback_certificate)
    monkeypatch.setattr(OAuthEngine, "_token_post", token_post)
    monkeypatch.setattr(OAuthEngine, "identity", identity)
    app = main.create_app(
        BootstrapSettings(
            database_url=os.environ["AETHER_TEST_DATABASE_URL"],
            vault_request_signing_key=b64u_encode(SERVER_PRIVATE_RAW),
            vault_delegate_origin=pins.origin,
            vault_delegate_signer=b64u_encode(pins.signer),
            vault_delegate_recipient=b64u_encode(pins.recipient),
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        http_client(
            transport=transport, base_url=phone.origin, headers=headers(b"p" * 32)
        ) as panel,
        http_client(
            transport=transport, base_url=phone.origin, headers=headers(b"d" * 32)
        ) as device,
        http_client(transport=transport, base_url=phone.origin) as callback,
        http_client(verify=tls, trust_env=False) as worker_http,
    ):
        runtime = app.state.vault_runtime
        service = await until(runtime.serving)
        delegate = CloudflareDelegate(pins, signer, worker_http)
        await runtime.prepare_delegate(service, auth)
        await delegate.activate(auth)
        await runtime.confirm_delegate(runtime.serving())
        opened = await panel.post("/api/providers/gmail/connect")
        assert opened.status_code == 200, opened.text
        state = parse_qs(urlsplit(opened.json()["redirect_url"]).query)["state"][0]
        path = "/api/oauth/google/callback"
        provider_return = {"state": state, "code": "synthetic-code"}
        assert (await callback.get(path, params=provider_return)).status_code == 428
        assert not exchanges
        route = "/api/v1/vault/delegate/permit"
        challenge = (await device.get(route)).json()["challenge"]
        permit = package(
            owner, install, recipient, refs=refs, keys=phone.category_keys, permit=challenge
        )
        await delegate.activate(permit, permit=True)
        assert (await device.post(route, json=permit)).status_code == 204
        await store.revoke_session(sha256(b"d" * 32).digest())
        assert (
            await callback.get(path, params=provider_return | {"code": "different"})
        ).status_code == 428
        assert not exchanges
        finished = await callback.get(path, params=provider_return)
        assert finished.status_code == 303, finished.text
        assert (await callback.get(path, params=provider_return)).status_code == 400
        assert exchanges == ["synthetic-code"]
        assert await store.pool.fetchval("SELECT count(*) FROM provider_connections") == 1
        assert (await delegate.control("status", auth["body"]))["used"] == 1
        assert (await delegate.control("permit_status", challenge))["state"] == "revoked"


@pytest.mark.integration
async def test_gmail_history_commits_the_sealed_event_and_cursor_with_the_phone_off(
    delegate_installation, paired, monkeypatch, tmp_path
):
    from fake_vault import FakeVault

    from aether.memory.event_rows import ScopedEventRows
    from aether.providers.google import GMAIL_READ
    from aether.providers.oauth import OAuthEngine
    from aether.providers.store import ProviderStore
    from aether.providers.types import ProviderConnection
    from aether.secret_store import SecretStore
    from aether.vault.keyed_work import poll_mail, refresh_provider

    pins, owner, signer, install, recipient, tls, _ = delegate_installation
    store, _, phone = paired
    row = await store.installation()
    fake = FakeVault(vault_id=phone.vault_id, keys=phone.category_keys)
    async with fake.acquire(b"g" * 16, "credential_write", [("credentials", 1)]) as scope:
        providers = ProviderStore.scoped(store.pool, scope, ver=1)
        await providers.upsert(
            ProviderConnection(
                provider="google",
                auth_mode="oauth",
                app="gmail",
                access_token="synthetic-expired-token",
                refresh_token="synthetic-refresh",
                scopes=GMAIL_READ,
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        await providers.set_sync("google", "gmail", "history_id", "10")
        secrets = SecretStore.scoped(store.pool, scope, ver=1)
        await secrets.set("GOOGLE_CLIENT_ID", "synthetic-client")
        await secrets.set("GOOGLE_CLIENT_SECRET", "synthetic-client-secret")
    assert await ProviderStore.refresh_due(store.pool) == ["google"]
    assert await ProviderStore.next_refresh(store.pool) is not None
    envelope = package(
        owner,
        install,
        recipient,
        epoch=row["epoch"],
        manifest_digest=b64u_encode(row["digest"]),
        keys=phone.category_keys,
        refs=[{"cat": cat, "ver": 1} for cat in ("credentials", "memory", "operations")],
        limit=2,
        use_cases=["provider.poll", "provider.refresh"],
    )
    requests = []
    config = tmp_path / "mail-test.yaml"
    config.write_text("providers:\n  gmail:\n    reconcile_minutes: 0\n")
    http_client = httpx.AsyncClient

    def gmail(request):
        assert request.headers["authorization"] == "Bearer synthetic-mail-token"
        part = request.url.path.rsplit("/", 1)[-1]
        requests.append(part)
        if part == "profile":
            return httpx.Response(200, json={"historyId": "13"})
        if part == "history":
            assert request.url.params["startHistoryId"] == "10"
            return httpx.Response(
                200,
                json={
                    "historyId": "13",
                    "history": [{"messagesAdded": [{"message": {"id": "m1"}}]}],
                },
            )
        assert part == "m1"
        return httpx.Response(
            200,
            json={
                "id": "m1",
                "threadId": "t1",
                "snippet": "A synthetic Gmail message",
                "labelIds": ["INBOX"],
                "payload": {
                    "headers": [
                        {"name": "From", "value": "test@example.test"},
                        {"name": "To", "value": "test@example.test"},
                        {"name": "Subject", "value": "Synthetic delivery"},
                    ]
                },
            },
        )

    def with_mock_provider(*args, **kwargs):
        if kwargs.get("timeout") == 8:
            kwargs["transport"] = httpx.MockTransport(gmail)
        return http_client(*args, **kwargs)

    async def refresh_token(_self, _endpoint, form):
        assert form["grant_type"] == "refresh_token"
        assert form["refresh_token"] == "synthetic-refresh"
        requests.append("refresh")
        return {"access_token": "synthetic-mail-token", "expires_in": 3600}

    monkeypatch.setattr(OAuthEngine, "_token_post", refresh_token)
    monkeypatch.setattr(main.httpx, "AsyncClient", with_mock_provider)
    async with http_client(verify=tls, trust_env=False) as http:
        delegate = CloudflareDelegate(pins, signer, http)
        async with VaultRuntime(store, signer, delegate=delegate) as runtime:
            service = await until(runtime.serving)
            await runtime.prepare_delegate(service, envelope)
            await delegate.activate(envelope)
            await runtime.confirm_delegate(runtime.serving())
            for token in (b"d", b"p"):
                await store.revoke_session(sha256(token * 32).digest())
        async with VaultRuntime(store, signer, delegate=delegate) as runtime:
            service = await until(runtime.serving)
            await refresh_provider(service, store.pool, "google")
            assert await ProviderStore.refresh_due(store.pool) == []
            await poll_mail(service, 1, str(config))
            with pytest.raises(VaultProtocolError, match="conflict"):
                await poll_mail(service, 1, str(config))
            assert requests == ["refresh", "profile", "history", "m1"]
            assert (await delegate.control("status", envelope["body"]))["used"] == 2
        async with fake.acquire(
            b"g" * 16, "panel_read", [("credentials", 1), ("memory", 1)]
        ) as scope:
            event_rows = ScopedEventRows(scope)
            token = event_rows.source_token("gmail")
            assert (
                await store.pool.fetchval(
                    "SELECT count(*) FROM events WHERE source_token = $1", token
                )
                == 1
            )
            providers = ProviderStore.scoped(store.pool, scope, ver=1)
            assert await providers.get_sync("google", "gmail", "history_id") == "13"
