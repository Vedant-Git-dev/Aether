"""Pairing, scoped sessions, owner consent and controls over the real router.

The phone is the tests-only software vault: it signs every enrollment,
session, control and consent body exactly as a native client would. The server
is the real vault router over a scratch database, so ticket consumption, CAS,
epoch binding and rate limits are the production code paths.
"""

from __future__ import annotations

import asyncio
import os
import time
from hashlib import sha256
from secrets import token_bytes

import httpx
import pytest
import reference_wire as wire
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI
from software_vault import SoftwareVault
from test_cloudflare_delegate import delegate_installation as delegate_installation
from test_cloudflare_delegate import package

from aether.vault import schema
from aether.vault.delegate import CloudflareDelegate
from aether.vault.http import router
from aether.vault.operator_pair import issue
from aether.vault.runtime import VaultRuntime
from aether.vault.signing import RequestSigner
from aether.vault.store import VaultStore

pytestmark = pytest.mark.integration

ORIGIN = "https://vault.example.test"
SERVER_PRIVATE = bytes(range(32, 64))
SERVER_SEED = schema.b64u_encode(SERVER_PRIVATE)
SERVER_PUBLIC = (
    ec.derive_private_key(int.from_bytes(SERVER_PRIVATE, "big"), ec.SECP256R1())
    .public_key()
    .public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
)


def phone() -> SoftwareVault:
    vault = SoftwareVault(
        vault_id=bytes(range(16)),
        device_id=bytes(range(16, 32)),
        origin=ORIGIN,
        server_public=SERVER_PUBLIC,
        server_kid=signer().kid,
        phone_private=bytes(range(1, 33)),
        hardware_master=bytes(range(32, 64)),
        ingress_private=bytes(range(64, 96)),
        recovery_entropy=bytes(range(32)),
    )
    vault.enroll()
    return vault


def signer() -> RequestSigner:
    return RequestSigner.from_scalar(SERVER_SEED)


def common(vault: SoftwareVault, kind: str, **extra):
    return {
        "v": 1,
        "type": kind,
        "vault": schema.b64u_encode(vault.vault_id),
        "device": schema.b64u_encode(vault.device_id),
        "epoch": vault.epoch,
        **extra,
    }


def signed(vault: SoftwareVault, body: dict) -> dict:
    return wire.sign_body(
        body, wire.ec_private_key(vault.phone_private), alg="ES256", kid=vault.phone_kid
    )


def pair_body(vault: SoftwareVault, **overrides) -> dict:
    body = common(
        vault,
        "pair",
        origin=vault.origin,
        server_kid=vault.server_kid,
        phone_pub=schema.b64u_encode(vault.phone_public),
        manifest_digest=schema.b64u_encode(wire.body_digest(vault.manifest_body)),
        nonce=schema.b64u_encode(token_bytes(32)),
        iat=int(time.time()),
    )
    body.update(overrides)
    return body


def pair_request(ticket: bytes, vault: SoftwareVault, **overrides) -> dict:
    return {
        "ticket": schema.b64u_encode(ticket),
        "signed": signed(vault, pair_body(vault, **overrides)),
        "manifest": vault.manifest,
    }


def client(runtime: VaultRuntime) -> httpx.AsyncClient:
    app = FastAPI()
    app.state.vault_runtime = runtime
    app.include_router(router)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=ORIGIN,
        headers={"Origin": ORIGIN},
    )


def intent16(code: str) -> str:
    raw = schema.b64u_decode(code, field="intent")
    return schema.b64u_encode(raw[:16])


def bearer(token: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {token['token']}"}


async def until(fn):
    async with asyncio.timeout(5):
        while True:
            try:
                if result := fn():
                    return result
            except Exception:
                pass
            await asyncio.sleep(0.01)


@pytest.fixture
async def pairing(db):
    vault = phone()
    store = VaultStore(db)
    ticket = token_bytes(32)
    await store.create_ticket(
        ticket_hash=sha256(ticket).digest(),
        vault_id=vault.vault_id,
        origin=ORIGIN,
        server_kid=signer().kid,
    )
    async with VaultRuntime(store, signer()) as runtime:
        yield runtime, store, vault, ticket


async def pair(runtime, vault, ticket, **overrides) -> httpx.Response:
    async with client(runtime) as http:
        return await http.post(
            schema.vault_path("pair"), json=pair_request(ticket, vault, **overrides)
        )


async def enable(runtime, vault, device, *, expected: int = 1) -> httpx.Response:
    async with client(runtime) as http:
        challenge = await http.post(
            schema.vault_path("challenge"),
            json={
                "vault": schema.b64u_encode(vault.vault_id),
                "device": schema.b64u_encode(vault.device_id),
                "purpose": "control",
            },
        )
        assert challenge.status_code == 200, challenge.text
        raw = schema.b64u_decode(challenge.json()["challenge"], field="challenge")
        body = common(
            vault,
            "control",
            op="enable",
            next_epoch=expected + 1,
            challenge=schema.b64u_encode(raw),
            iat=int(time.time()),
        )
        return await http.post(
            schema.vault_path("control"), headers=bearer(device), json=signed(vault, body)
        )


async def test_pair_installs_once_and_burns_the_ticket(pairing) -> None:
    runtime, store, vault, ticket = pairing
    first = await pair(runtime, vault, ticket)
    assert first.status_code == 200, first.text
    assert set(first.json()) == {"token", "expires"}

    row = await store.installation()
    assert row["state"] == "locked"
    assert row["epoch"] == 1

    second = await pair(runtime, vault, ticket)
    assert second.status_code == 409
    assert second.json() == {"code": "conflict"}


async def test_reissued_ticket_uses_the_vault_from_the_saved_recovery_kit(db):
    database_url = os.environ["AETHER_TEST_DATABASE_URL"]
    first = await issue(database_url, ORIGIN, SERVER_SEED)
    refreshed = await issue(database_url, ORIGIN, SERVER_SEED)
    assert refreshed["vault"] == first["vault"]
    assert refreshed["ticket"] != first["ticket"]
    assert await db.fetchval("SELECT count(*) FROM vault_ticket WHERE consumed_at IS NULL") == 1


async def test_pair_refuses_a_foreign_signer_origin_or_digest(pairing) -> None:
    runtime, store, vault, ticket = pairing
    response = await pair(runtime, vault, ticket, server_kid=schema.b64u_encode(b"\x00" * 32))
    assert response.status_code == 401
    assert response.json() == {"code": "bad_signature"}

    response = await pair(runtime, vault, ticket, manifest_digest=schema.b64u_encode(b"\x11" * 32))
    assert response.status_code == 400
    assert response.json() == {"code": "bad_field"}

    other = SoftwareVault(
        vault_id=vault.vault_id,
        device_id=vault.device_id,
        origin="https://attacker.example",
        server_public=SERVER_PUBLIC,
        server_kid=signer().kid,
        phone_private=bytes(range(1, 33)),
        hardware_master=bytes(range(32, 64)),
        ingress_private=bytes(range(64, 96)),
        recovery_entropy=bytes(range(32)),
    )
    other.enroll()
    response = await pair(runtime, other, ticket)
    assert response.status_code == 409
    assert response.json() == {"code": "conflict"}
    assert await store.installation() is None


async def test_challenge_is_rate_limited(pairing) -> None:
    runtime, _, vault, ticket = pairing
    assert (await pair(runtime, vault, ticket)).status_code == 200
    request = {
        "vault": schema.b64u_encode(vault.vault_id),
        "device": schema.b64u_encode(vault.device_id),
        "purpose": "device_session",
    }
    async with client(runtime) as http:
        codes = [
            (await http.post(schema.vault_path("challenge"), json=request)).status_code
            for _ in range(7)
        ]
    assert codes[:6] == [200] * 6
    assert codes[6] == 429


async def test_device_session_rejects_replay_and_a_stale_epoch(pairing) -> None:
    runtime, _, vault, ticket = pairing
    paired = (await pair(runtime, vault, ticket)).json()

    async with client(runtime) as http:
        challenge = (
            await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(vault.vault_id),
                    "device": schema.b64u_encode(vault.device_id),
                    "purpose": "device_session",
                },
            )
        ).json()
        body = common(
            vault,
            "device_session",
            challenge=challenge["challenge"],
            iat=int(time.time()),
        )
        first = await http.post(schema.vault_path("device_session"), json=signed(vault, body))
        assert first.status_code == 200, first.text
        replay = await http.post(schema.vault_path("device_session"), json=signed(vault, body))
        assert replay.status_code == 410
        assert replay.json() == {"code": "expired_challenge"}

        stale = common(
            vault,
            "device_session",
            challenge=challenge["challenge"],
            iat=int(time.time()),
            epoch=vault.epoch + 1,
        )
        wrong_epoch = await http.post(
            schema.vault_path("device_session"), json=signed(vault, stale)
        )
        assert wrong_epoch.status_code == 409

        forged = await http.post(
            schema.vault_path("device_session"),
            json=wire.sign_body(
                body, wire.ec_private_key(bytes(range(2, 34))), alg="ES256", kid=vault.phone_kid
            ),
        )
        assert forged.status_code == 401

    assert paired["token"]


async def test_enable_requires_current_device_bearer_but_lock_reconciles_lost_enable(
    pairing,
) -> None:
    runtime, store, vault, ticket = pairing
    device = (await pair(runtime, vault, ticket)).json()
    vault_id, device_id = map(schema.b64u_encode, (vault.vault_id, vault.device_id))
    async with client(runtime) as http:

        async def control(op: str, epoch: int, headers=None):
            challenge = await http.post(
                schema.vault_path("challenge"),
                json={"vault": vault_id, "device": device_id, "purpose": "control"},
            )
            envelope = signed(
                vault,
                common(
                    vault,
                    "control",
                    epoch=epoch,
                    op=op,
                    next_epoch=epoch + 1,
                    challenge=challenge.json()["challenge"],
                    iat=int(time.time()),
                ),
            )
            response = await http.post(schema.vault_path("control"), headers=headers, json=envelope)
            return response, envelope

        assert (await control("enable", 1))[0].status_code == 401
        assert (await store.installation())["state"] == "locked"
        assert (await control("enable", 1, bearer(device)))[0].status_code == 200
        # The phone still believes the installation is at epoch 1 when the enable response is lost.
        stale, _ = await control("lock", 1)
        assert stale.status_code == 409
        assert stale.json() == {"code": "stale_generation"}
        lock, envelope = await control("lock", 2)
        assert lock.json() == {"state": "locked", "epoch": 3}
        assert (await http.post(schema.vault_path("control"), json=envelope)).json() == lock.json()
        assert (await store.installation())["epoch"] == 3


async def test_enable_then_lock_advances_the_epoch_and_retires_sessions(pairing) -> None:
    runtime, store, vault, ticket = pairing
    device = (await pair(runtime, vault, ticket)).json()
    enabled = await enable(runtime, vault, device)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json() == {"state": "available", "epoch": 2}

    row = await store.installation()
    assert (row["state"], row["epoch"]) == ("available", 2)

    async with client(runtime) as http:
        stale = await http.get(schema.vault_path("status"), headers=bearer(device))
    assert stale.status_code == 401

    vault.enable()
    async with client(runtime) as http:
        fresh = (
            await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(vault.vault_id),
                    "device": schema.b64u_encode(vault.device_id),
                    "purpose": "device_session",
                },
            )
        ).json()
        session = await http.post(
            schema.vault_path("device_session"),
            json=signed(
                vault,
                common(
                    vault,
                    "device_session",
                    challenge=fresh["challenge"],
                    iat=int(time.time()),
                ),
            ),
        )
        assert session.status_code == 200, session.text

        lock = (
            await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(vault.vault_id),
                    "device": schema.b64u_encode(vault.device_id),
                    "purpose": "control",
                },
            )
        ).json()
        body = common(
            vault,
            "control",
            op="lock",
            next_epoch=vault.epoch + 1,
            challenge=lock["challenge"],
            iat=int(time.time()),
        )
        denied = await http.post(schema.vault_path("control"), json=signed(vault, body))
        assert denied.status_code == 200, denied.text
        assert denied.json() == {"state": "locked", "epoch": 3}

        duplicate = await http.post(schema.vault_path("control"), json=signed(vault, body))
        assert duplicate.status_code == 200
        assert duplicate.json() == {"state": "locked", "epoch": 3}

        gone = await http.get(schema.vault_path("status"), headers=bearer(session.json()))
    # the bearer is from the previous epoch; the vault is now locked, so the
    # panel must show the lock rather than an ambiguous sign-out
    assert gone.status_code == 423
    assert gone.json() == {"code": "locked"}

    async with client(runtime) as http:
        assert (
            await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(vault.vault_id),
                    "device": schema.b64u_encode(vault.device_id),
                    "purpose": "device_session",
                },
            )
        ).status_code == 200


async def test_a_control_signed_for_an_old_base_never_applies(pairing) -> None:
    runtime, store, vault, ticket = pairing
    paired = await pair(runtime, vault, ticket)
    assert paired.status_code == 200, paired.text
    assert (await enable(runtime, vault, paired.json())).status_code == 200
    vault.enable()

    async with client(runtime) as http:
        # A fresh challenge, but the body still claims the previous base epoch.
        challenge = (
            await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(vault.vault_id),
                    "device": schema.b64u_encode(vault.device_id),
                    "purpose": "control",
                },
            )
        ).json()
        stale = common(
            vault,
            "control",
            op="lock",
            next_epoch=2,
            challenge=challenge["challenge"],
            iat=int(time.time()),
            epoch=1,
        )
        # signed with an epoch the row no longer holds
        response = await http.post(schema.vault_path("control"), json=signed(vault, stale))
        assert response.status_code == 409
        assert response.json() == {"code": "stale_generation"}
    assert (await store.installation())["state"] == "available"


async def test_panel_consent_and_token_are_bound_to_one_intent(pairing) -> None:
    runtime, _, vault, ticket = pairing
    paired = await pair(runtime, vault, ticket)
    assert paired.status_code == 200, paired.text
    assert (await enable(runtime, vault, paired.json())).status_code == 200
    vault.enable()

    secret = token_bytes(32)
    other_secret = token_bytes(32)
    async with client(runtime) as http:

        async def intent_for(value: bytes) -> dict:
            response = await http.post(
                schema.vault_path("panel_intent"),
                json={"challenge_hash": schema.b64u_encode(sha256(value).digest())},
            )
            assert response.status_code == 200, response.text
            return response.json()

        intent = await intent_for(secret)
        other = await intent_for(other_secret)

        premature = await http.post(
            schema.vault_path("panel_token"),
            json={"intent": intent16(intent["intent"]), "secret": schema.b64u_encode(secret)},
        )
        assert premature.status_code == 401

        forged = signed(
            vault,
            common(
                vault,
                "panel_consent",
                intent=intent16(intent["intent"]),
                challenge_hash=schema.b64u_encode(sha256(other_secret).digest()),
                iat=int(time.time()),
            ),
        )
        mismatch = await http.post(schema.vault_path("panel_consent"), json=forged)
        assert mismatch.status_code == 409

        consent = signed(
            vault,
            common(
                vault,
                "panel_consent",
                intent=intent16(intent["intent"]),
                challenge_hash=schema.b64u_encode(sha256(secret).digest()),
                iat=int(time.time()),
            ),
        )
        assert (
            await http.post(schema.vault_path("panel_consent"), json=consent)
        ).status_code == 204

        wrong = await http.post(
            schema.vault_path("panel_token"),
            json={"intent": intent16(intent["intent"]), "secret": schema.b64u_encode(other_secret)},
        )
        assert wrong.status_code == 401

        issued = await http.post(
            schema.vault_path("panel_token"),
            json={"intent": intent16(intent["intent"]), "secret": schema.b64u_encode(secret)},
        )
        assert issued.status_code == 200, issued.text
        assert set(issued.json()) == {"token", "expires"}

        replay = await http.post(
            schema.vault_path("panel_token"),
            json={"intent": intent16(intent["intent"]), "secret": schema.b64u_encode(secret)},
        )
        assert replay.status_code == 401

        # the second intent's secret cannot open the first intent
        cross = await http.post(
            schema.vault_path("panel_token"),
            json={"intent": intent16(other["intent"]), "secret": schema.b64u_encode(secret)},
        )
        assert cross.status_code == 401

        assert (
            await http.post(
                schema.vault_path("panel_intent"),
                json={"challenge_hash": schema.b64u_encode(sha256(secret).digest())},
                headers={"Origin": "https://evil.example"},
            )
        ).status_code == 401
        assert (
            await http.post(
                schema.vault_path("panel_intent"),
                json={"challenge_hash": schema.b64u_encode(sha256(secret).digest())},
                headers={"Origin": ""},
            )
        ).status_code == 401

        status = await http.get(schema.vault_path("status"), headers=bearer(issued.json()))
    assert status.json() == {"state": "available", "epoch": vault.epoch}


async def test_consent_after_a_lock_cannot_mint_a_session(pairing) -> None:
    runtime, store, vault, ticket = pairing
    paired = await pair(runtime, vault, ticket)
    assert paired.status_code == 200, paired.text
    assert (await enable(runtime, vault, paired.json())).status_code == 200
    vault.enable()

    secret = token_bytes(32)
    async with client(runtime) as http:
        intent = (
            await http.post(
                schema.vault_path("panel_intent"),
                json={"challenge_hash": schema.b64u_encode(sha256(secret).digest())},
            )
        ).json()

        lock = (
            await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(vault.vault_id),
                    "device": schema.b64u_encode(vault.device_id),
                    "purpose": "control",
                },
            )
        ).json()
        body = common(
            vault,
            "control",
            op="lock",
            next_epoch=vault.epoch + 1,
            challenge=lock["challenge"],
            iat=int(time.time()),
        )
        assert (
            await http.post(schema.vault_path("control"), json=signed(vault, body))
        ).status_code == 200
        vault.lock()

        consent = signed(
            vault,
            common(
                vault,
                "panel_consent",
                intent=intent16(intent["intent"]),
                challenge_hash=schema.b64u_encode(sha256(secret).digest()),
                iat=int(time.time()),
            ),
        )
        response = await http.post(schema.vault_path("panel_consent"), json=consent)
        assert response.status_code == 423
        assert response.json() == {"code": "locked"}
    assert (await store.installation())["state"] == "locked"


async def test_sign_out_revokes_the_session_it_was_issued_against(pairing) -> None:
    runtime, store, vault, ticket = pairing
    paired = await pair(runtime, vault, ticket)
    assert paired.status_code == 200, paired.text
    assert (await enable(runtime, vault, paired.json())).status_code == 200
    vault.enable()
    async with client(runtime) as http:
        challenge = (
            await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(vault.vault_id),
                    "device": schema.b64u_encode(vault.device_id),
                    "purpose": "device_session",
                },
            )
        ).json()
        session = (
            await http.post(
                schema.vault_path("device_session"),
                json=signed(
                    vault,
                    common(
                        vault,
                        "device_session",
                        challenge=challenge["challenge"],
                        iat=int(time.time()),
                    ),
                ),
            )
        ).json()
        assert (
            await http.get(schema.vault_path("status"), headers=bearer(session))
        ).status_code == 200
        assert (
            await http.post(schema.vault_path("sign_out"), headers=bearer(session))
        ).status_code == 204
        revoked = await http.get(schema.vault_path("status"), headers=bearer(session))
    assert revoked.status_code == 401


@pytest.mark.parametrize("persistence", ["browser", "app"])
async def test_persistent_panel_sessions_keep_origin_and_revocation_checks(pairing, persistence):
    runtime, store, vault, ticket = pairing
    paired = await pair(runtime, vault, ticket)
    assert (await enable(runtime, vault, paired.json())).status_code == 200
    vault.enable()
    secret = token_bytes(32)
    challenge_hash = schema.b64u_encode(sha256(secret).digest())
    origin = ORIGIN if persistence == "browser" else schema.SHELL_ORIGIN
    async with client(runtime) as http:
        intent = (
            await http.post(
                schema.vault_path("panel_intent"),
                json={"challenge_hash": challenge_hash},
                headers={"Origin": origin},
            )
        ).json()
        intent_id = intent16(intent["intent"])
        consent = signed(
            vault,
            common(
                vault,
                "panel_consent",
                intent=intent_id,
                challenge_hash=challenge_hash,
                iat=int(time.time()),
            ),
        )
        assert (
            await http.post(schema.vault_path("panel_consent"), json=consent)
        ).status_code == 204
        response = await http.post(
            schema.vault_path("panel_token"),
            params={"persist": persistence},
            headers={"Origin": origin},
            json={"intent": intent_id, "secret": schema.b64u_encode(secret)},
        )
        assert response.status_code == 200, response.text
        session = response.json()
        assert session["persistent"] is True
        status = schema.vault_path("status")
        assert (await http.get(status)).json() == {"pairing_required": False}
        if persistence == "browser":
            cookie = response.headers["set-cookie"]
            assert cookie.startswith("__Host-aether-panel=")
            assert all(flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=strict"))
            assert (
                await http.post(status, headers={"Origin": schema.SHELL_ORIGIN})
            ).status_code == 401
            resumed = await http.post(status)
            assert resumed.json() == {
                "token": session["token"],
                "state": "available",
                "epoch": vault.epoch,
            }
        else:
            assert "set-cookie" not in response.headers
            assert (await http.post(status)).status_code == 204

        token_hash = sha256(schema.b64u_decode(session["token"], field="token")).digest()
        assert await store._pool.fetchval(
            "SELECT expires_at = 'infinity' FROM vault_session WHERE session_hash = $1",
            token_hash,
        )
        assert (await http.get(status, headers=bearer(session))).status_code == 200
        signed_out = await http.post(schema.vault_path("sign_out"), headers=bearer(session))
        assert signed_out.status_code == 204
        if persistence == "browser":
            assert "Max-Age=0" in signed_out.headers["set-cookie"]
        assert (await http.get(status, headers=bearer(session))).status_code == 401
        assert (await http.post(status)).status_code == 204


async def test_ws_ticket_requires_a_live_panel_session_and_the_pinned_origin(pairing) -> None:
    runtime, _, vault, ticket = pairing
    paired = await pair(runtime, vault, ticket)
    assert paired.status_code == 200, paired.text
    assert (await enable(runtime, vault, paired.json())).status_code == 200
    vault.enable()

    secret = token_bytes(32)
    async with client(runtime) as http:
        intent = (
            await http.post(
                schema.vault_path("panel_intent"),
                json={"challenge_hash": schema.b64u_encode(sha256(secret).digest())},
            )
        ).json()
        assert (
            await http.post(
                schema.vault_path("panel_consent"),
                json=signed(
                    vault,
                    common(
                        vault,
                        "panel_consent",
                        intent=intent16(intent["intent"]),
                        challenge_hash=schema.b64u_encode(sha256(secret).digest()),
                        iat=int(time.time()),
                    ),
                ),
            )
        ).status_code == 204
        panel = (
            await http.post(
                schema.vault_path("panel_token"),
                json={"intent": intent16(intent["intent"]), "secret": schema.b64u_encode(secret)},
            )
        ).json()

        anonymous = await http.post(schema.vault_path("ws_ticket"))
        assert anonymous.status_code == 401

        foreign = await http.post(
            schema.vault_path("ws_ticket"),
            headers={**bearer(panel), "Origin": "https://evil.example"},
        )
        assert foreign.status_code == 401

        issued = await http.post(schema.vault_path("ws_ticket"), headers=bearer(panel))
        assert issued.status_code == 200, issued.text
        assert set(issued.json()) == {"ticket", "expires"}
        raw = schema.b64u_decode(issued.json()["ticket"], field="ticket")

        first = await runtime.store.consume_ws_ticket(sha256(raw).digest())
        assert first is not None
        assert first["origin"] == ORIGIN
        assert await runtime.store.consume_ws_ticket(sha256(raw).digest()) is None


@pytest.mark.parametrize("direct", [False, True])
async def test_push_registration_requires_current_device_and_a_fresh_signature(pairing, direct):
    runtime, store, vault, ticket = pairing
    device = (await pair(runtime, vault, ticket)).json()

    async with client(runtime) as http:

        async def registration(topic, *, purpose="push_registration", provider="fcm"):
            challenge = await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(vault.vault_id),
                    "device": schema.b64u_encode(vault.device_id),
                    "purpose": purpose,
                },
            )
            assert challenge.status_code == 200
            return signed(
                vault,
                common(
                    vault,
                    "push_registration",
                    challenge=challenge.json()["challenge"],
                    provider=provider,
                    registration=topic,
                    iat=int(time.time()),
                ),
            )

        path = schema.vault_path("push_registration")
        first, second = (schema.b64u_encode(token_bytes(32)) for _ in range(2))
        body = await registration(first)
        assert (await http.post(path, json=body)).status_code == 401
        assert (await http.post(path, json=body, headers=bearer(device))).status_code == 204
        assert (await http.post(path, json=body, headers=bearer(device))).status_code == 410
        wrong = await registration(second, purpose="device_session")
        assert (await http.post(path, json=wrong, headers=bearer(device))).status_code == 410
        assert (await store.installation())["fcm_topic"] == first
        assert not (await store.installation())["fcm_notices"]
        target = "synthetic:registration-token-with-no-device" if direct else second
        provider = "fcm-device-notify" if direct else "fcm-notify"
        body = await registration(target, provider=provider)
        response = await http.post(path, json=body, headers=bearer(device))
        assert response.status_code == 204 and not response.content
        row = await store.installation()
        assert row["fcm_device_token"] == (target if direct else None)
        assert row["fcm_topic"] == (first if direct else second)
        assert row["fcm_notices"]
        stale = await registration(first)
        assert (await enable(runtime, vault, device)).status_code == 200
        assert (await http.post(path, json=stale, headers=bearer(device))).status_code == 401
        assert (await store.installation())["fcm_topic"] == (first if direct else second)


async def restore_request(http, old, new, *, epoch, **overrides):
    challenge = await http.post(
        schema.vault_path("challenge"),
        json={
            key: value
            for key, value in common(new, "restore").items()
            if key in {"vault", "device"}
        }
        | {"purpose": "restore"},
    )
    assert challenge.status_code == 200, challenge.text
    body = common(
        new,
        "restore",
        challenge=challenge.json()["challenge"],
        previous_digest=schema.b64u_encode(wire.body_digest(old.manifest_body)),
        new_manifest_digest=schema.b64u_encode(wire.body_digest(new.manifest_body)),
        new_phone_pub=schema.b64u_encode(new.phone_public),
        iat=int(time.time()),
    )
    body.update({"epoch": epoch, **overrides})
    recovery = wire.sign_body(
        body,
        wire.ed25519_private_key(old.recovery.sign_seed),
        alg="Ed25519",
        kid=wire.signer_id(old.recovery.sign_public),
    )
    return {"signed": signed(new, body), "recovery": recovery, "manifest": new.manifest}


async def test_restore_replaces_signer_atomically_and_stays_locked(pairing):
    runtime, store, old, ticket = pairing
    old_token = (await pair(runtime, old, ticket)).json()
    assert (await enable(runtime, old, old_token)).status_code == 200
    service = await until(runtime.serving)
    new = phone()
    new.manifest_body, new.manifest = old.manifest_body, old.manifest
    new.epoch = 2
    new.restore(new.phrase, new.manifest, new_device_id=b"r" * 16, now=int(time.time()))

    async with client(runtime) as http:

        async def recover_session(device, epoch):
            challenge = await http.post(
                schema.vault_path("challenge"),
                json={
                    "vault": schema.b64u_encode(device.vault_id),
                    "device": schema.b64u_encode(device.device_id),
                    "purpose": "device_session",
                },
            )
            proof = common(
                device,
                "device_session",
                challenge=challenge.json()["challenge"],
                iat=int(time.time()),
            )
            proof["epoch"] = epoch
            return await http.post(schema.vault_path("device_session"), json=signed(device, proof))

        old_session = await recover_session(old, 2)
        assert old_session.status_code == 200
        old_token = old_session.json()
        request = await restore_request(http, old, new, epoch=2)
        forged = {**request, "recovery": request["signed"]}
        assert (await http.post(schema.vault_path("restore"), json=forged)).status_code == 401
        assert await store.load(old.vault_id) is not None
        responses = await asyncio.gather(
            *(http.post(schema.vault_path("restore"), json=request) for _ in range(2))
        )
        assert sorted(response.status_code for response in responses) == [200, 409]
        winner = next(response for response in responses if response.status_code == 200)
        assert winner.headers["cache-control"] == "no-store"
        assert service.closed
        row = await store.installation()
        assert (row["device_id"], row["epoch"], row["state"], row["revision"]) == (
            new.device_id,
            3,
            "locked",
            2,
        )
        assert (
            await http.get(schema.vault_path("status"), headers=bearer(winner.json()))
        ).json() == {"state": "locked", "epoch": 3}
        assert (
            await http.get(schema.vault_path("status"), headers=bearer(old_token))
        ).status_code == 401
        assert (await recover_session(old, 3)).status_code == 401
        resumed = await recover_session(new, 3)
        assert resumed.status_code == 200
        assert (
            await http.get(schema.vault_path("status"), headers=bearer(resumed.json()))
        ).json() == {
            "state": "locked",
            "epoch": 3,
        }
        stale = await restore_request(http, old, new, epoch=2)
        assert (await http.post(schema.vault_path("restore"), json=stale)).status_code == 409


async def test_restore_rejects_stale_manifest_and_one_use_challenge(pairing):
    runtime, store, old, ticket = pairing
    assert (await pair(runtime, old, ticket)).status_code == 200
    new = phone()
    new.manifest_body, new.manifest = old.manifest_body, old.manifest
    new.restore(new.phrase, new.manifest, new_device_id=b"r" * 16, now=int(time.time()))

    async with client(runtime) as http:
        stale = await restore_request(
            http, old, new, epoch=1, previous_digest=schema.b64u_encode(b"x" * 32)
        )
        assert (await http.post(schema.vault_path("restore"), json=stale)).status_code == 409
        unknown = await restore_request(
            http, old, new, epoch=1, challenge=schema.b64u_encode(b"x" * 32)
        )
        assert (await http.post(schema.vault_path("restore"), json=unknown)).status_code == 410
        assert (await store.installation())["device_id"] == old.device_id


def rotation_manifest(vault, cat):
    from copy import deepcopy

    body = deepcopy(vault.manifest_body)
    key = token_bytes(32)
    current = next(e for e in body["entries"] if e["cat"] == cat and e["status"] == "active")
    current["status"] = "read_only"
    entry = vault._entry(cat, current["ver"] + 1, "active", key)
    body["entries"].append(entry)
    body["entries"].sort(key=lambda e: (e["cat"], e["ver"]))
    if cat == "ingress":
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        public = X25519PrivateKey.from_private_bytes(key).public_key().public_bytes_raw()
        body["ingress_public"].append({"ver": entry["ver"], "public": schema.b64u_encode(public)})
    body["epoch"] = vault.epoch
    body["revision"] += 1
    body["previous_digest"] = schema.b64u_encode(wire.body_digest(vault.manifest_body))
    return signed(vault, body), key


async def test_rotation_checkpoint_retry_and_workspace_token_cutover(pairing, db):
    from fake_vault import FakeVault

    from aether.vault.rotation import Rotation
    from aether.workspace.store import Workspace

    runtime, store, phone, ticket = pairing
    assert (await pair(runtime, phone, ticket)).status_code == 200
    manifest, key = rotation_manifest(phone, "workspace")
    old = ("workspace", 1)
    new = ("workspace", 2)
    fake = FakeVault(vault_id=phone.vault_id, keys={old: phone.category_keys[old], new: key})
    task = b"t" * 16
    async with fake.acquire(task, "panel_write", [old]) as scope:
        await Workspace.scoped(db, scope).write_raw("user", "workspace canary")
        old_token = scope.token("workspace.name", "USER.md")
    row = await store.installation()
    job = Rotation.verify(row, manifest)
    assert job.category == "workspace"

    async def stage(boot):
        await job.stage(store, boot)
        return True

    await until(lambda: runtime._leader)
    assert await runtime._transition(phone.vault_id, 1, row["generation"], stage)
    assert (await store.installation())["revision"] == 1
    assert await runtime._transition(phone.vault_id, 1, row["generation"], stage)

    async with fake.acquire(task, "maintenance", [old, new]) as scope:

        async def commit(boot):
            return await job.commit(store, boot, scope)

        ciphertext = await db.fetchval("SELECT content_enc FROM workspace_files")
        with pytest.raises(RuntimeError):

            async def interrupted(boot):
                async with store._mutation(boot) as conn:
                    await job.rewrite(conn, scope)
                    raise RuntimeError("interrupted")

            await runtime._transition(phone.vault_id, 1, row["generation"], interrupted)
        assert await db.fetchval("SELECT content_enc FROM workspace_files") == ciphertext
        assert await runtime._transition(phone.vault_id, 1, row["generation"], commit)

    assert (await store.installation())["revision"] == 2
    assert not await db.fetchval("SELECT 1 FROM workspace_files WHERE name_token = $1", old_token)
    async with fake.acquire(task, "panel_read", [new]) as scope:
        assert await Workspace.scoped(db, scope, ver=2).read("user") == "workspace canary"
    async with fake.acquire(task, "panel_read", [old, new]) as scope:
        from aether.memory.storage import ScopedStore

        assert (
            ScopedStore(scope, cat="workspace", ver=2).unseal_bytes(
                ciphertext,
                table="workspace_files",
                column="content_enc",
                row_id=await db.fetchval("SELECT id FROM workspace_files"),
            )
            == b"workspace canary"
        )


@pytest.fixture
async def rotation_delegate(pairing, delegate_installation):
    runtime, _, phone, _ = pairing
    pins, owner, server, install, recipient, tls, _ = delegate_installation
    async with httpx.AsyncClient(verify=tls, trust_env=False) as http:
        client = CloudflareDelegate(pins, server, http)
        runtime.delegate.client = client

        async def provision(challenge, new_key):
            old, new = ((ref["cat"], ref["ver"]) for ref in challenge["refs"])
            envelope = package(
                owner,
                install,
                recipient,
                permit=challenge,
                keys={old: phone.category_keys[old], new: new_key},
            )
            assert (await client.activate(envelope, permit=True))["state"] == "active"
            return envelope

        yield provision


async def test_rotation_http_requires_owner_grant_and_retries_queued_ingress(
    pairing, rotation_delegate, db
):
    runtime, store, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "ingress")
    await store.reserve_queue(queue_id=b"q" * 16, vault_id=phone.vault_id, ingress_ver=1)
    async with client(runtime) as http:
        path = "/api/v1/vault/delegate/rotation"
        data = {"manifest": manifest}
        assert (await http.post(path, json=data)).status_code == 401
        prepared = await http.post(path, json=data, headers=bearer(device))
        assert prepared.status_code == 200, prepared.text
        grant = await rotation_delegate(prepared.json()["challenge"], key)
        forged = await http.post(
            path, json={**data, "authorization": manifest}, headers=bearer(device)
        )
        assert forged.status_code == 400
        blocked = await http.post(
            path, json={**data, "authorization": grant}, headers=bearer(device)
        )
        assert blocked.status_code == 409
        assert (await store.installation())["revision"] == 1
        assert await db.fetchval("SELECT state FROM vault_rotation") == "prepared"
        await db.execute("DELETE FROM vault_ingress_queue")
        old_grant = await http.post(
            path, json={**data, "authorization": grant}, headers=bearer(device)
        )
        assert old_grant.status_code == 410
        retry = await http.post(path, json=data, headers=bearer(device))
        grant = await rotation_delegate(retry.json()["challenge"], key)
        committed = await http.post(
            path, json={**data, "authorization": grant}, headers=bearer(device)
        )
        assert committed.status_code == 200, committed.text
        assert committed.json()["state"] == "committed"
        recovered = await http.post(path, json=data, headers=bearer(device))
        assert recovered.json() == committed.json()
        head = await http.get(schema.vault_path("manifest"), headers=bearer(device))
        assert head.json() == manifest
        assert await db.fetchval("SELECT state FROM vault_rotation") == "committed"


async def test_rotation_http_installs_native_handles_and_rewrites_media(
    pairing, rotation_delegate, db
):
    from fake_vault import FakeVault

    from aether.config import MediaConfig
    from aether.media.store import MediaStore

    runtime, _, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "media")
    old, new = ("media", 1), ("media", 2)
    fake = FakeVault(vault_id=phone.vault_id, keys={old: phone.category_keys[old], new: key})
    task = b"t" * 16
    content = b"synthetic rotation media"
    async with fake.acquire(task, "panel_read", [old]) as scope:
        media = MediaStore.scoped(db, scope, MediaConfig())
        ref = await media.put(content, filename="synthetic.txt", origin="telegram")
        old_tag = scope.dedup("media.content", content)
    async with client(runtime) as http:
        data = {"manifest": manifest}
        path = "/api/v1/vault/delegate/rotation"
        prepared = await http.post(path, json=data, headers=bearer(device))
        assert prepared.status_code == 200, prepared.text
        grant = await rotation_delegate(prepared.json()["challenge"], key)
        committed = await http.post(
            path, json={**data, "authorization": grant}, headers=bearer(device)
        )
        assert committed.status_code == 200, committed.text
    assert not await db.fetchval("SELECT 1 FROM media_blobs WHERE dedup_mac = $1", old_tag)
    async with fake.acquire(task, "panel_read", [old, new]) as scope:
        media = MediaStore.scoped(db, scope, MediaConfig(), ver=2)
        assert (await media.get(ref.media_id)).data == content
        assert (await media.put(content, origin="telegram")).media_id == ref.media_id


async def test_operations_rotation_preserves_and_opens_audit_history(
    pairing, rotation_delegate, db
):
    from fake_vault import FakeVault

    from aether.authz.audit import AuditLog, audit_page_versions

    runtime, _, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "operations")
    old, new = ("operations", 1), ("operations", 2)
    fake = FakeVault(vault_id=phone.vault_id, keys={old: phone.category_keys[old], new: key})
    task = b"t" * 16
    async with fake.acquire(task, "turn", [old]) as scope:
        audit = AuditLog.scoped(db, scope)
        await audit.append(actor="owner", tool_name="workspace.read", decision="allow")
        original_head = (await audit.verify_chain()).head_hash
    async with client(runtime) as http:
        data = {"manifest": manifest}
        path = "/api/v1/vault/delegate/rotation"
        prepared = await http.post(path, json=data, headers=bearer(device))
        assert prepared.status_code == 200, prepared.text
        grant = await rotation_delegate(prepared.json()["challenge"], key)
        committed = await http.post(
            path, json={**data, "authorization": grant}, headers=bearer(device)
        )
        assert committed.status_code == 200, committed.text
    async with fake.acquire(task, "panel_read", [old, new]) as scope:
        audit = AuditLog.scoped(db, scope, ver=2)
        assert (await audit.verify_chain()).head_hash == original_head
        assert (await audit.recent())[0]["tool_name"] == "workspace.read"
        await audit.append(actor="owner", tool_name="workspace.write", decision="allow")
        assert (await audit.verify_chain()).ok
        assert [entry["tool_name"] for entry in await audit.recent()] == [
            "workspace.write",
            "workspace.read",
        ]
        assert await audit_page_versions(db, 1, 0) == {2}
        assert await audit_page_versions(db, 1, 1) == {1}


async def test_rotation_preserves_opaque_forgotten_event(pairing, rotation_delegate, db):
    from fake_vault import FakeVault

    from aether.config import ContactsConfig
    from aether.memory.events import EventStore
    from aether.vault.scope import VaultLocked

    runtime, store, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "memory")
    old, new = ("memory", 1), ("memory", 2)
    vault = FakeVault(vault_id=phone.vault_id, keys={old: phone.category_keys[old], new: key})
    task = b"t" * 16
    async with vault.acquire(task, "drain", [old]) as scope:
        tombstone = scope.dedup("event.dedup", b"dedup:opaque")
    await db.execute(
        "INSERT INTO forgotten_events (dedup_mac, source_token) VALUES ($1, $2)",
        tombstone,
        b"s" * 32,
    )
    async with client(runtime) as http:
        path = "/api/v1/vault/delegate/rotation"
        data = {"manifest": manifest}
        prepare = await http.post(path, json=data, headers=bearer(device))
        assert prepare.status_code == 200, prepare.text
        grant = await rotation_delegate(prepare.json()["challenge"], key)
        committed = await http.post(
            path, json={**data, "authorization": grant}, headers=bearer(device)
        )
        assert committed.status_code == 200, committed.text
        assert (await store.installation())["revision"] == 2
        assert await db.fetchval("SELECT dedup_mac FROM forgotten_events") == tombstone
        assert await store.retained_event_refs(phone.vault_id) == (("memory", 1),)
    async with vault.acquire(task, "drain", [new]) as scope:
        events = EventStore.scoped(db, scope, None, ContactsConfig(), ver=2)
        with pytest.raises(VaultLocked):
            await events.ingest(
                source="gmail", kind="message", payload={"text": "forgotten"}, dedup_key="opaque"
            )
    async with vault.acquire(task, "drain", [old, new]) as scope:
        events = EventStore.scoped(db, scope, None, ContactsConfig(), ver=2)
        replay = await events.ingest(
            source="gmail", kind="message", payload={"text": "forgotten"}, dedup_key="opaque"
        )
        assert not replay.stored and replay.reason == "forgotten"


async def test_lock_fences_a_rotation_before_its_shadow_can_commit(
    pairing, rotation_delegate, db, monkeypatch
):
    from aether.vault.rotation import Rotation

    runtime, store, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "workspace")
    ready, fenced = asyncio.Event(), asyncio.Event()
    rewrite = Rotation.rewrite
    fence = runtime.rotation.fence

    async def paused(self, conn, scope, tables=None):
        applied = await rewrite(self, conn, scope, tables)
        ready.set()
        await asyncio.wait_for(fenced.wait(), 3)
        return applied

    def fence_and_continue(vault, epoch):
        fence(vault, epoch)
        fenced.set()

    monkeypatch.setattr(Rotation, "rewrite", paused)
    monkeypatch.setattr(runtime.rotation, "fence", fence_and_continue)
    async with client(runtime) as http:
        path = "/api/v1/vault/delegate/rotation"
        data = {"manifest": manifest}
        prepare = await http.post(path, json=data, headers=bearer(device))
        assert prepare.status_code == 200, prepare.text
        grant = await rotation_delegate(prepare.json()["challenge"], key)
        commit = asyncio.create_task(
            http.post(path, json={**data, "authorization": grant}, headers=bearer(device))
        )
        await asyncio.wait_for(ready.wait(), 3)
        challenge = await http.post(
            schema.vault_path("challenge"),
            json={
                "vault": schema.b64u_encode(phone.vault_id),
                "device": schema.b64u_encode(phone.device_id),
                "purpose": "control",
            },
        )
        proof = common(
            phone,
            "control",
            challenge=challenge.json()["challenge"],
            op="lock",
            next_epoch=2,
            iat=int(time.time()),
        )
        lock = await http.post(schema.vault_path("control"), json=signed(phone, proof))
        assert lock.status_code == 200, lock.text
        assert (await commit).json() == {"code": "expired_request"}
        assert (await store.installation())["revision"] == 1
        assert await db.fetchval("SELECT state FROM vault_rotation") == "prepared"


async def test_maintenance_expiry_after_rewrite_rolls_back_publication(
    pairing, rotation_delegate, db, monkeypatch
):
    from aether.vault.rotation import Rotation

    runtime, store, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "workspace")
    rewrite = Rotation.rewrite

    async def expire(self, conn, scope, tables=None):
        result = await rewrite(self, conn, scope, tables)
        next(iter(runtime.rotation._active)).expires = 0
        return result

    monkeypatch.setattr(Rotation, "rewrite", expire)
    async with client(runtime) as http:
        path = "/api/v1/vault/delegate/rotation"
        data = {"manifest": manifest}
        prepare = await http.post(path, json=data, headers=bearer(device))
        grant = await rotation_delegate(prepare.json()["challenge"], key)
        response = await http.post(
            path, json={**data, "authorization": grant}, headers=bearer(device)
        )
        assert response.json() == {"code": "expired_request"}
        assert (await store.installation())["revision"] == 1
        assert await db.fetchval("SELECT state FROM vault_rotation") == "prepared"


async def test_maintenance_authorization_is_retired_on_leadership_loss(pairing, rotation_delegate):
    runtime, store, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    boot = await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "workspace")
    async with client(runtime) as http:
        path = "/api/v1/vault/delegate/rotation"
        data = {"manifest": manifest}
        prepare = await http.post(path, json=data, headers=bearer(device))
        retired = await rotation_delegate(prepare.json()["challenge"], key)
        boot.lost.set()
        await until(lambda: runtime._leader if runtime._leader is not boot else None)
        assert runtime.rotation._pending is None
        stale = await http.post(
            path, json={**data, "authorization": retired}, headers=bearer(device)
        )
        assert stale.status_code == 410
        assert (await store.installation())["revision"] == 1
        prepare = await http.post(path, json=data, headers=bearer(device))
        fresh = await rotation_delegate(prepare.json()["challenge"], key)
        assert (
            await http.post(path, json={**data, "authorization": fresh}, headers=bearer(device))
        ).status_code == 200


async def test_rotation_resumes_verified_rows_under_a_fresh_grant(
    pairing, rotation_delegate, db, monkeypatch
):
    from fake_vault import FakeVault

    from aether.vault import rotation
    from aether.workspace.store import Workspace

    monkeypatch.setattr(rotation, "_BATCH_ROWS", 1)
    runtime, store, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    boot = await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "workspace")
    old, new = ("workspace", 1), ("workspace", 2)
    fake = FakeVault(vault_id=phone.vault_id, keys={old: phone.category_keys[old], new: key})
    task = b"t" * 16
    async with fake.acquire(task, "panel_write", [old]) as scope:
        workspace = Workspace.scoped(db, scope)
        await workspace.write_raw("user", "first canary")
        await workspace.write_raw("identity", "second canary")

    async with client(runtime) as http:
        path = "/api/v1/vault/delegate/rotation"
        data = {"manifest": manifest}

        async def advance():
            prepare = await http.post(path, json=data, headers=bearer(device))
            assert prepare.status_code == 200, prepare.text
            grant = await rotation_delegate(prepare.json()["challenge"], key)
            result = await http.post(
                path, json={**data, "authorization": grant}, headers=bearer(device)
            )
            assert result.status_code == 200, result.text
            return result.json()["state"]

        assert await advance() == "progress"
        assert (await store.installation())["revision"] == 1
        staged = await db.fetchval("SELECT payload_enc FROM vault_rotation_shadow")
        assert b"canary" not in staged
        boot.lost.set()
        await until(lambda: runtime._leader if runtime._leader is not boot else None)
        assert await advance() == "committed"
    assert await db.fetchval("SELECT count(*) FROM vault_rotation_shadow") == 0
    async with fake.acquire(task, "panel_read", [new]) as scope:
        workspace = Workspace.scoped(db, scope, ver=2)
        assert await workspace.read("user") == "first canary"
        assert await workspace.read("identity") == "second canary"


async def test_operations_rotation_preserves_opaque_and_rekeys_reconstructible_receipts(
    pairing, rotation_delegate, db
):
    from fake_vault import FakeVault

    from aether.connectors.processed import ProcessedUpdates

    runtime, _, phone, ticket = pairing
    device = (await pair(runtime, phone, ticket)).json()
    await until(lambda: runtime._leader)
    manifest, key = rotation_manifest(phone, "operations")
    old, new = ("operations", 1), ("operations", 2)
    fake = FakeVault(vault_id=phone.vault_id, keys={old: phone.category_keys[old], new: key})
    task = b"t" * 16
    async with fake.acquire(task, "drain", [old]) as scope:
        receipts = ProcessedUpdates.scoped(db, scope)
        assert await receipts.record("telegram", 42)
        assert not await receipts.record("telegram", 42)
        opaque = scope.token("processed.update", "telegram:43")
        await db.execute(
            "INSERT INTO processed_updates (source, dedup_token) VALUES ('telegram', $1)", opaque
        )
        old_active = scope.token("processed.update", "telegram:42")
    async with client(runtime) as http:
        path = "/api/v1/vault/delegate/rotation"
        data = {"manifest": manifest}
        prepare = await http.post(path, json=data, headers=bearer(device))
        grant = await rotation_delegate(prepare.json()["challenge"], key)
        committed = await http.post(
            path, json={**data, "authorization": grant}, headers=bearer(device)
        )
        assert committed.status_code == 200, committed.text
    assert not await db.fetchval(
        "SELECT 1 FROM processed_updates WHERE dedup_token = $1", old_active
    )
    assert await db.fetchval("SELECT 1 FROM processed_updates WHERE dedup_token = $1", opaque)
    async with fake.acquire(task, "drain", [old, new]) as scope:
        receipts = ProcessedUpdates.scoped(db, scope)
        assert not await receipts.record("telegram", 42)
        assert not await receipts.record("telegram", 43)
        assert await receipts.record("telegram", 44)


async def test_restore_admission_precedes_signature_work(pairing, monkeypatch):
    runtime, _, _, _ = pairing
    attempts = []

    async def verify_cost():
        from aether.vault.errors import VaultProtocolError

        attempts.append(True)
        raise VaultProtocolError("unpaired")

    monkeypatch.setattr(runtime.pairing, "_installation", verify_cost)
    async with client(runtime) as http:
        requests = [
            await http.post(
                schema.vault_path("restore"), json={"signed": {}, "recovery": {}, "manifest": {}}
            )
            for _ in range(7)
        ]
    assert [reply.status_code for reply in requests] == [503] * 6 + [429]
    assert len(attempts) == 6


async def test_recovery_authority_successor_rejects_old_phrase_proof(pairing):
    from copy import deepcopy

    runtime, store, old, ticket = pairing
    device = (await pair(runtime, old, ticket)).json()
    await until(lambda: runtime._leader)
    entropy = token_bytes(32)
    replacement = wire.recovery_keys(entropy, old.vault_id)
    successor = deepcopy(old.manifest_body)
    successor.update(
        recovery_public=schema.b64u_encode(replacement.hpke_public),
        recovery_verify=schema.b64u_encode(replacement.sign_public),
        revision=2,
        previous_digest=schema.b64u_encode(wire.body_digest(old.manifest_body)),
    )
    for item in successor["entries"]:
        ref = (item["cat"], item["ver"])
        item["backup"] = wire.backup_wrap(
            replacement.hpke_public, old.vault_id, *ref, old.category_keys[ref]
        )
    manifest = signed(old, successor)
    async with client(runtime) as http:
        path = schema.vault_path("recovery_authority")
        assert (await http.post(path, json=manifest)).status_code == 401
        changed = await http.post(path, json=manifest, headers=bearer(device))
        assert changed.status_code == 200, changed.text
        assert (
            schema.loads_strict((await store.installation())["pins"])["recovery_verify"]
            == successor["recovery_verify"]
        )

        old.manifest_body, old.manifest = successor, manifest
        new = phone()
        new.manifest_body, new.manifest = successor, manifest
        new.recovery = replacement
        new.restore(
            wire.phrase_from_entropy(entropy),
            manifest,
            new_device_id=b"r" * 16,
            now=int(time.time()),
        )
        request = await restore_request(http, old, new, epoch=1)
        assert (await http.post(schema.vault_path("restore"), json=request)).status_code == 401
        old.recovery = replacement
        request = await restore_request(http, old, new, epoch=1)
        assert (await http.post(schema.vault_path("restore"), json=request)).status_code == 200
