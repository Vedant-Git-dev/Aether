"""Pinned synthetic Worker responses for backend tests with controlled issuance barriers."""

from __future__ import annotations

import asyncio
import time
from hashlib import sha256

import httpx
import pytest
import reference_wire as wire
from cryptography.hazmat.primitives.asymmetric import ec, x25519

from aether import main
from aether.vault import schema
from aether.vault.delegate import CloudflareDelegate, DelegatePins, binding, digest
from aether.vault.errors import VaultProtocolError
from aether.vault.signing import RequestSigner


class SyntheticWorker:
    def __init__(self, phone, signer):
        self.phone = phone
        self.server = signer
        self.owner = RequestSigner.from_scalar(schema.b64u_encode(bytes(range(1, 33))))
        self.signer = RequestSigner(ec.derive_private_key(7, ec.SECP256R1()))
        self.recipient = x25519.X25519PrivateKey.generate()
        self.pins = DelegatePins(
            "https://delegate.example.test",
            self.signer.public,
            self.recipient.public_key().public_bytes_raw(),
        )
        self.auth = None
        self.permits = {}
        self.requests = []
        self.gate = None

    def package(self, item, *, use_cases=None, permit=None, refs=None):
        from test_cloudflare_delegate import package

        if use_cases is None:
            use_cases = sorted(
                name
                for name, (operation, _) in schema.USE_CASES.items()
                if operation not in {"maintenance", "credential_write"}
                and name != "provider.oauth_callback"
            )
        allowed = set().union(*(schema.USE_CASES[name][1] for name in use_cases))
        refs = refs or [
            {"cat": cat, "ver": ver}
            for cat, ver in sorted(item.entries)
            if cat in allowed and item.entries[cat, ver] in {"active", "read_only"}
        ]
        install = {
            "vault": schema.b64u_encode(item.vault_id),
            "device": schema.b64u_encode(item.device_id),
            "audience": self.pins.origin,
            "server": schema.b64u_encode(self.server.public),
            "delegate_signer": schema.b64u_encode(self.signer.public),
        }
        return package(
            self.owner,
            install,
            self.recipient,
            epoch=item.epoch,
            manifest_digest=schema.b64u_encode(item.digest),
            use_cases=use_cases,
            refs=refs,
            keys=self.phone.category_keys,
            limit=None,
            permit=permit,
        )

    async def activate(self, runtime, *, use_cases=None):
        from test_lease_http import until

        service = await until(runtime.serving)
        envelope = self.package(service.installation, use_cases=use_cases)
        await runtime.prepare_delegate(runtime.serving(), envelope, sha256(b"revoke").digest())
        await runtime.delegate.client.activate(envelope)
        await runtime.confirm_delegate(runtime.serving())
        return runtime.serving()

    async def authorize_permit(self, runtime, refs):
        service = runtime.serving()
        payload = await runtime.credential_permits.pending(service)
        challenge = payload["challenge"]
        envelope = self.package(
            service.installation, use_cases=challenge["use_cases"], refs=refs, permit=challenge
        )
        await self.client.activate(envelope, permit=True)
        await runtime.credential_permits.confirm(service, envelope)
        return challenge

    async def seed_permit(self, runtime, refs):
        service = runtime.serving()
        fields = {
            "session": sha256(b"p" * 32).digest(),
            "digest": sha256(b"synthetic vault seed").digest(),
            "use_case": "panel.credential_set",
            "label": "Seed a synthetic credential",
        }
        with pytest.raises(VaultProtocolError, match="credential_confirmation"):
            await runtime.credential_permits.request(service, **fields)
        await self.authorize_permit(runtime, [{"cat": cat, "ver": ver} for cat, ver in refs])
        return await runtime.credential_permits.request(service, **fields)

    async def submit(self, runtime, call, use_case="panel.credential_set"):
        pending = await call()
        assert (pending.status_code, pending.json()) == (428, {"code": "credential_confirmation"})
        challenge = await self.authorize_permit(
            runtime, [{"cat": "credentials", "ver": 1}, {"cat": "operations", "ver": 1}]
        )
        assert challenge["use_cases"] == [use_case]
        return await call()

    async def respond(self, request):
        body = schema.loads_strict(request.content)["body"]
        route = request.url.path.rsplit("/", 1)[-1]
        if route == "activate":
            self.auth = body
        elif route == "permit":
            self.permits[body["grant"]] = body
        is_permit = route == "permit" or route.startswith("permit_")
        auth = self.permits.get(body["grant"]) if is_permit else self.auth
        if route in {
            "activate",
            "status",
            "register",
            "finish",
            "revoke",
            "permit",
            "permit_status",
            "permit_finish",
        }:
            used = len({item["job"] for item in self.requests if item["grant"] == body["grant"]})
            response = {
                "v": 1,
                "type": "delegate_status",
                "vault": body["vault"],
                "request_digest": digest(body),
                "server_time": int(time.time()),
                "grant": auth["grant"] if auth else None,
                "sequence": auth["sequence"] if auth else 0,
                "exp": auth["exp"] if auth else None,
                "task_limit": auth["task_limit"] if auth else None,
                "used": used,
                "state": (
                    ("revoked" if route in {"revoke", "permit_finish"} else "active")
                    if auth
                    else "setup_required"
                ),
            }
            return httpx.Response(200, json=self.signer._sign(response))
        assert route in {"issue", "renew", "permit_issue"}
        self.requests.append(body)
        if body["use_case"] not in auth["use_cases"]:
            return httpx.Response(403, json={"error": "bad_scope"})
        if self.gate is not None:
            error = await self.gate(body)
            if error is not None:
                status, code = error
                return httpx.Response(status, json={"error": code})
        header = binding(body) | {
            field: body[field]
            for field in ("boot", "task", "request", "nonce", "refs", "epk", "iat")
        }
        header.update(
            type="delegate_lease",
            request_digest=digest(body),
            lease=body["request"],
            exp=min(auth["exp"], body["iat"] + body["ttl"]),
            parent_exp=auth["exp"],
        )
        keys = [
            ref | {"key": schema.b64u_encode(self.phone.category_keys[ref["cat"], ref["ver"]])}
            for ref in body["refs"]
        ]
        box = wire.hpke_seal(
            schema.b64u_decode(body["epk"], field="epk"),
            "delegate-lease",
            header,
            schema.canonical_bytes({"keys": keys}),
        )
        return httpx.Response(200, json=self.signer._sign(header | {"box": box}))

    def pause(self):
        requests = asyncio.Queue()

        async def gate(body):
            release = asyncio.get_running_loop().create_future()
            requests.put_nowait((body, release))
            return await release

        self.gate = gate
        return requests


@pytest.fixture
async def synthetic_worker(paired, monkeypatch):
    _, signer, phone = paired
    worker = SyntheticWorker(phone, signer)
    monkeypatch.setattr(wire, "HPKE_USAGES", {*wire.HPKE_USAGES, "delegate-lease"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(worker.respond)) as http:
        worker.client = CloudflareDelegate(worker.pins, signer, http)
        original = main.VaultRuntime

        def runtime(*args, **kwargs):
            return original(*args, **(kwargs | {"delegate": worker.client}))

        monkeypatch.setattr(main, "VaultRuntime", runtime)
        yield worker
