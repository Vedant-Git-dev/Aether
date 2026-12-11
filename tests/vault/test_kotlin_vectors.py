from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
import reference_wire as wire

from aether.vault import schema
from aether.vault.delegate import validate_authorization
from aether.vault.errors import VaultProtocolError
from aether.vault.signing import verify_pinned_es256

KOTLIN = Path(__file__).with_name("vectors") / "kotlin"


def load(name: str) -> dict:
    return json.loads((KOTLIN / name).read_text(encoding="utf-8"))


def test_kotlin_hpke_vector_opens_and_reproduces_bytes() -> None:
    fixture = load("hpke_kotlin.json")
    assert fixture["aad"] == schema.b64u_encode(schema.canonical_bytes(fixture["header"]))
    assert fixture["info"] == "aether/v1/" + fixture["usage"]
    plaintext = schema.b64u_decode(fixture["plaintext"], field="plaintext")
    assert (
        wire.hpke_open(
            schema.b64u_decode(fixture["recipient_private"], field="recipient_private"),
            fixture["usage"],
            fixture["header"],
            fixture["box"],
        )
        == plaintext
    )
    resealed = wire.hpke_seal(
        schema.b64u_decode(fixture["recipient_public"], field="recipient_public"),
        fixture["usage"],
        fixture["header"],
        plaintext,
        ephemeral_private=schema.b64u_decode(
            fixture["ephemeral_private"], field="ephemeral_private"
        ),
    )
    assert resealed == fixture["box"]


def test_kotlin_hpke_vector_rejects_a_changed_aad() -> None:
    fixture = load("hpke_kotlin.json")
    header = copy.deepcopy(fixture["header"])
    header["lease"] = schema.b64u_encode(b"\xff" * 16)
    with pytest.raises(VaultProtocolError) as caught:
        wire.hpke_open(
            schema.b64u_decode(fixture["recipient_private"], field="recipient_private"),
            fixture["usage"],
            header,
            fixture["box"],
        )
    assert caught.value.code == "denied"


def test_kotlin_ed25519_vector_verifies() -> None:
    fixture = load("ed25519_kotlin.json")
    body = wire.verify_body(
        fixture["envelope"],
        wire.ed25519_public_key(schema.b64u_decode(fixture["public"], field="public")),
        algorithms=("Ed25519",),
    )
    schema.validate_body(body, expected_type="restore")
    assert fixture["body_b64"] == schema.b64u_encode(schema.canonical_bytes(body))
    assert fixture["signing_input"] == (
        fixture["envelope"]["protected"] + "." + fixture["body_b64"]
    )
    assert body == fixture["body"]


def test_kotlin_ed25519_vector_rejects_a_changed_body() -> None:
    fixture = load("ed25519_kotlin.json")
    envelope = copy.deepcopy(fixture["envelope"])
    envelope["body"]["iat"] += 1
    with pytest.raises(VaultProtocolError) as caught:
        wire.verify_body(
            envelope,
            wire.ed25519_public_key(schema.b64u_decode(fixture["public"], field="public")),
            algorithms=("Ed25519",),
        )
    assert caught.value.code == "bad_signature"


def test_kotlin_es256_vector_verifies() -> None:
    fixture = load("es256_kotlin.json")
    body = wire.verify_body(
        fixture["envelope"],
        wire.ec_public_key(schema.b64u_decode(fixture["public"], field="public")),
    )
    schema.validate_body(body, expected_type="pair")
    assert fixture["body_b64"] == schema.b64u_encode(schema.canonical_bytes(body))
    assert fixture["signing_input"] == (
        fixture["envelope"]["protected"] + "." + fixture["body_b64"]
    )


def test_kotlin_es256_vector_rejects_a_changed_body() -> None:
    fixture = load("es256_kotlin.json")
    envelope = copy.deepcopy(fixture["envelope"])
    envelope["body"]["nonce"] = schema.b64u_encode(b"\xff" * 32)
    with pytest.raises(VaultProtocolError) as caught:
        wire.verify_body(
            envelope,
            wire.ec_public_key(schema.b64u_decode(fixture["public"], field="public")),
        )
    assert caught.value.code == "bad_signature"


@pytest.mark.parametrize(
    ("name", "kind"), (("grant", "lease_grant"), ("deny", "lease_denied"), ("control", "control"))
)
def test_kotlin_lease_exchange(name: str, kind: str) -> None:
    fixture = json.loads((KOTLIN.parent / "lease_exchange.json").read_text(encoding="utf-8"))
    envelope = load("lease_exchange.json")[name]
    body = wire.verify_body(
        envelope,
        wire.ec_public_key(schema.b64u_decode(fixture["phone_public"], field="phone_public")),
    )
    schema.validate_body(body, expected_type=kind)
    request = fixture["envelope"]["body"]
    for field in ("vault", "device", "epoch"):
        assert body[field] == request[field]
    if name == "control":
        assert body["op"] == "lock"
        assert body["next_epoch"] == request["epoch"] + 1
        return
    assert body["request_digest"] == fixture["digest"]
    for field in ("boot", "task", "request", "nonce"):
        assert body[field] == request[field]
    if name == "grant":
        header = {key: value for key, value in body.items() if key != "box"}
        plaintext = wire.hpke_open(
            schema.b64u_decode(fixture["recipient_private"], field="recipient_private"),
            "grant",
            header,
            body["box"],
        )
        assert json.loads(plaintext) == {
            "keys": [
                {**ref, "key": schema.b64u_encode(bytes([index + 1]) * 32)}
                for index, ref in enumerate(request["refs"])
            ]
        }
        assert body["exp"] == min(body["iat"], request["iat"]) + request["ttl"]
    else:
        assert body["reason"] == "bad_scope"


def test_kotlin_cloudflare_package_preserves_signed_wire() -> None:
    vector = load("delegate_package.json")
    public = schema.b64u_decode(vector["phone_public"], field="owner signer")
    body = verify_pinned_es256(vector["envelope"], pinned_public=public)
    assert validate_authorization(body) == body
