"""Pairing, scoped sessions, owner consent and controls over the real router.

The phone is the tests-only software vault: it signs every enrollment,
session, control and consent body exactly as a native client would. The server
is the real vault router over a scratch database, so ticket consumption, CAS,
epoch binding and rate limits are the production code paths.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_bytes

import httpx
import pytest
import reference_wire as wire
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI
from software_vault import SoftwareVault

from aether.vault import schema
from aether.vault.http import router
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
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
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


async def test_push_registration_requires_current_device_and_a_fresh_signature(pairing):
    runtime, store, vault, ticket = pairing
    device = (await pair(runtime, vault, ticket)).json()

    async with client(runtime) as http:

        async def registration(topic, *, purpose="push_registration"):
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
                    provider="fcm",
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
        body = await registration(second)
        response = await http.post(path, json=body, headers=bearer(device))
        assert response.status_code == 204 and not response.content
        assert (await store.installation())["fcm_topic"] == second
        stale = await registration(first)
        assert (await enable(runtime, vault, device)).status_code == 200
        assert (await http.post(path, json=stale, headers=bearer(device))).status_code == 401
        assert (await store.installation())["fcm_topic"] == second
