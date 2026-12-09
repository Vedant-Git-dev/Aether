from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
import reference_wire as wire
from cryptography.hazmat.primitives.asymmetric import ec

from aether.vault import native, native_grant, schema
from aether.vault.delegate import CloudflareDelegate, DelegatePins, binding, digest
from aether.vault.errors import VaultProtocolError
from aether.vault.scope import Location, VaultClosed, VaultExhausted, VaultLocked
from aether.vault.service import Installation, LeaseService
from aether.vault.signing import RequestSigner
from aether.vault.store import VaultStore

pytestmark = pytest.mark.integration

VAULT = b"v" * 16
PHONE = b"p" * 16
DIGEST = b"m" * 32
GRANT = b"g" * 16
REF = ("memory", 1)
REFS = [{"cat": "memory", "ver": 1}]


@pytest.fixture
async def running(db, monkeypatch):
    try:
        native._sodium()
        native_grant._openssl()
    except VaultLocked as exc:
        pytest.skip(str(exc))
    monkeypatch.setitem(schema.USE_CASES, "test.turn", ("turn", frozenset({"memory"})))
    monkeypatch.setattr(wire, "HPKE_USAGES", {*wire.HPKE_USAGES, "delegate-lease"})
    server = RequestSigner(ec.generate_private_key(ec.SECP256R1()))
    worker = RequestSigner(ec.generate_private_key(ec.SECP256R1()))
    store = VaultStore(db)
    await store.create(
        vault_id=VAULT,
        device_id=PHONE,
        digest=DIGEST,
        manifest=b"manifest",
        pins=b"pins",
        state="available",
    )
    clock = [time.time()]
    deadline = int(clock[0]) + 300
    state = await store.load(VAULT)
    auth = {
        "v": 1,
        "vault": schema.b64u_encode(VAULT),
        "device": schema.b64u_encode(PHONE),
        "epoch": state["epoch"],
        "manifest_digest": schema.b64u_encode(DIGEST),
        "grant": schema.b64u_encode(GRANT),
        "sequence": 1,
        "exp": deadline,
        "use_cases": ["test.turn"],
        "state": "active",
        "refs": REFS,
    }
    await db.execute(
        "INSERT INTO vault_delegate (vault_id, device_id, grant_id, sequence, epoch, manifest_digest,"
        " certificate_digest, expires_at, use_cases, refs, state, revoke_digest)"
        " VALUES ($1,$2,$3,1,$4,$5,$5,$6,$7,$8::jsonb,'active',$5)",
        VAULT,
        PHONE,
        GRANT,
        state["epoch"],
        DIGEST,
        deadline,
        auth["use_cases"],
        schema.canonical_bytes(REFS).decode(),
    )
    response = SimpleNamespace(
        requests=[],
        entered=asyncio.Event(),
        wait=None,
        error=None,
        retry_after=None,
        updates={},
        signer=worker,
    )

    async def issue(request):
        body = schema.loads_strict(request.content)["body"]
        response.requests.append(body)
        response.entered.set()
        if response.wait is not None:
            await response.wait.wait()
        if response.error:
            status, code = response.error
            headers = {"Retry-After": str(response.retry_after)} if response.retry_after else {}
            return httpx.Response(status, headers=headers, json={"error": code})
        header = binding(body) | {
            name: body[name] for name in ("boot", "task", "request", "nonce", "refs", "epk", "iat")
        }
        header.update(
            type="delegate_lease",
            request_digest=digest(body),
            lease=schema.b64u_encode(b"l" * 16),
            exp=min(deadline, body["iat"] + body["ttl"]),
            parent_exp=deadline,
        )
        header.update(response.updates)
        box = wire.hpke_seal(
            schema.b64u_decode(body["epk"], field="epk"),
            "delegate-lease",
            header,
            schema.canonical_bytes({"keys": [REFS[0] | {"key": schema.b64u_encode(b"k" * 32)}]}),
        )
        return httpx.Response(200, json=response.signer._sign(header | {"box": box}))

    async with (
        store.serving_boot() as boot,
        httpx.AsyncClient(transport=httpx.MockTransport(issue)) as http,
    ):
        state = await store.load(VAULT)
        installation = Installation(
            VAULT,
            PHONE,
            state["generation"],
            state["epoch"],
            DIGEST,
            server.kid,
            worker.public,
            {REF: "active"},
        )
        delegate = CloudflareDelegate(
            DelegatePins("https://delegate.test", worker.public, b"r" * 32), server, http
        )
        service = LeaseService(
            store,
            boot,
            installation,
            server,
            delegate=delegate,
            authorization=auth,
            wall=lambda: clock[0],
            monotonic=lambda: clock[0],
        )
        try:
            yield service, store, clock, response
        finally:
            service.close()
            await service.drain()


async def request(service, task=b"t" * 16):
    return await service.begin(
        task=task,
        operation="turn",
        use_case="test.turn",
        refs=[REF],
        ttl=60,
        writes={REF: 1},
    )


async def test_quota_retry_honors_hint_and_allows_only_one_recovery_probe(running):
    service, _, clock, worker = running
    worker.error = (429, "rate_limited")
    worker.retry_after = 200
    with pytest.raises(VaultProtocolError, match="^delegate_unavailable$"):
        await request(service)
    clock[0] += 199
    with pytest.raises(VaultProtocolError, match="^delegate_unavailable$"):
        await request(service)
    assert len(worker.requests) == 1

    clock[0] += 1
    worker.error = None
    worker.entered.clear()
    worker.wait = asyncio.Event()
    one = asyncio.create_task(request(service))
    await asyncio.wait_for(worker.entered.wait(), 5)
    with pytest.raises(VaultProtocolError, match="^delegate_unavailable$"):
        await request(service, b"u" * 16)
    worker.wait.set()
    assert (await (await one).wait()).refs == (REF,)
    assert len(worker.requests) == 2


async def test_coalesces_outstanding_request_and_installs_exact_grant_once(running):
    service, _, _, worker = running
    ticket, same = await asyncio.gather(request(service), request(service))
    assert ticket is same
    assert len(worker.requests) == 1
    scope = await ticket.wait()
    assert scope.refs == (REF,)
    location = Location("memory", 1, "events", "payload_enc", "42")
    assert scope.open(location, scope.seal(location, b"sample")) == b"sample"
    with pytest.raises(VaultExhausted):
        scope.seal(location, b"another write")
    service.end(scope.task)
    assert scope.closed
    assert not service._tickets


async def test_refuses_wrong_signer_boot_deadline_and_exhausted_authorization(running):
    service, _, clock, worker = running
    signer = worker.signer
    worker.signer = RequestSigner(ec.generate_private_key(ec.SECP256R1()))
    with pytest.raises(VaultProtocolError, match="^bad_signature$"):
        await request(service)
    worker.signer = signer
    worker.updates = {"boot": schema.b64u_encode(b"b" * 16)}
    with pytest.raises(VaultProtocolError, match="^bad_scope$"):
        await request(service)
    worker.updates.clear()
    worker.error = (409, "authorization_exhausted")
    with pytest.raises(VaultProtocolError, match="^authorization_exhausted$"):
        await request(service)
    worker.error = None
    worker.entered.clear()
    worker.wait = asyncio.Event()
    pending = asyncio.create_task(request(service))
    await asyncio.wait_for(worker.entered.wait(), 5)
    clock[0] += 31
    worker.wait.set()
    with pytest.raises(VaultProtocolError, match="^expired_request$"):
        await pending
    assert not service._tickets


async def test_cancel_during_acceptance_prevents_opening(running, monkeypatch):
    service, store, _, _ = running
    reserve = store.reserve_aead
    started, proceed = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        started.set()
        await proceed.wait()
        return await reserve(**kwargs)

    monkeypatch.setattr(store, "reserve_aead", delayed)
    monkeypatch.setattr(
        service._recipient, "open_delegate_slots", lambda _: pytest.fail("opened a cancelled lease")
    )
    pending = asyncio.create_task(request(service))
    await asyncio.wait_for(started.wait(), 5)
    ticket = service._tickets[b"t" * 16]
    service.end(b"t" * 16)
    proceed.set()
    with pytest.raises(VaultProtocolError, match="^conflict$"):
        await pending
    with pytest.raises(VaultProtocolError, match="^conflict$"):
        await ticket.wait()


async def test_expired_scope_denies_key_use_before_timer_runs(running):
    service, _, clock, _ = running
    ticket = await request(service)
    scope = await ticket.wait()
    clock[0] += 60
    with pytest.raises(VaultClosed, match="expired"):
        scope.require(*REF)
    assert scope.closed


async def test_closing_one_scope_leaves_another_usable_until_clock_discontinuity(running):
    service, _, clock, _ = running
    first, second = await asyncio.gather(request(service), request(service, b"o" * 16))
    one, two = await first.wait(), await second.wait()
    service.end(one.task)
    assert one.closed
    two.require(*REF)
    service._wall = lambda: clock[0] - 10
    with pytest.raises(VaultClosed, match="clock continuity"):
        two.require(*REF)
    assert two.closed
