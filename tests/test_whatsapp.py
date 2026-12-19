"""Offline bridge contract, supervision, and shared chat lifecycle."""

import asyncio
import json
import secrets
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fakes import FakeConfigStore, FakeSurfaceConnector
from pydantic import ValidationError

import aether.connectors.whatsapp as wa
from aether.agent.loop import SurfaceFanout
from aether.config import AppConfig, Settings
from aether.config_store import ConfigManager
from aether.connectors import build_messaging_connectors
from aether.connectors.whatsapp import transport
from aether.connectors.whatsapp.protocol import (
    MAX_FRAME,
    Binding,
    Change,
    Control,
    Frame,
    Load,
    ProtocolError,
    Records,
    Save,
    Status,
)
from aether.connectors.whatsapp.store import DEVICE
from aether.memory.crypto import Cipher
from aether.memory.entities import Sender
from aether.memory.events import is_allowlisted


class FakeBridge:
    def __init__(self):
        self.started = asyncio.Event()
        self.restored = asyncio.Event()
        self.closed = asyncio.Event()
        self.commands = []
        self.ack = None
        self.failure = None

    async def start(self):
        self.started.set()

    async def close(self):
        self.closed.set()

    async def exchange(self, request):
        msg = request.payload
        self.commands.append(msg.kind)
        status = Status(state="disconnected", capabilities=["restore"])
        if msg.kind == "restore":
            self.account = msg.account
            status = Load(revision=msg.revision, key=DEVICE)
        elif isinstance(msg, Records) and msg.value:
            self.restored.set()
            status = Status(state="disconnected", capabilities=["restore"], account=self.account)
        elif msg.kind == "stop":
            status = Save(
                revision=msg.revision,
                changes=[Change(namespace="session", ref="peer", value=secrets.token_urlsafe())],
            )
        elif msg.kind == "records":
            self.ack = msg.revision
        elif msg.kind == "ping":
            status = Status(state="disconnected", capabilities=["restore"], account=self.account)
        if self.failure:
            status = await self.failure(request, status)
        return Frame.decode(request.model_copy(update={"payload": status}).encode())


@pytest.fixture
def config():
    config = AppConfig()
    config.messaging.whatsapp.enabled = True
    config.messaging.whatsapp.mode = "personal"
    return config


@pytest.fixture
def cipher():
    return Cipher(secrets.token_bytes(32))


@pytest.fixture
async def linked(db, config, cipher):
    fake = FakeBridge()
    connector = wa.WhatsAppConnector(config, db, cipher, transport=lambda: fake)
    await connector.store.bind(
        Binding(
            account="own",
            owner="own",
            destination="own",
            mode="personal",
            permission=4,
            mapping_revision=2,
        ),
        secrets.token_urlsafe(),
    )
    yield connector, fake
    await connector.stop()


async def wait(event):
    await asyncio.wait_for(event.wait(), 3)


async def test_config_and_shared_contacts(config, cipher):
    settings = Settings.without_env_file()
    defaults = AppConfig()
    fake = FakeBridge()
    connector = wa.WhatsAppConnector(defaults, None, cipher, transport=lambda: fake)
    assert not build_messaging_connectors(settings, defaults, whatsapp=connector)
    await connector.start()
    defaults.messaging.whatsapp.enabled = True
    await connector.start()
    assert connector.problem and connector.state == "disconnected" and not fake.started.is_set()
    for invalid in (
        {"mode": "other"},
        {"enabled": "yes"},
        {"owner_id": "123"},
        {"token": "anything"},
    ):
        with pytest.raises(ValidationError):
            AppConfig.model_validate({"messaging": {"whatsapp": invalid}})
    for platform in ("telegram", "discord"):
        with pytest.raises(ValidationError):
            AppConfig.model_validate({"messaging": {platform: {"owner_id": "42"}}})
    manager = ConfigManager(FakeConfigStore(), settings, config)
    for mode, override, allowed in (
        ("off", None, True),
        ("enforce", None, False),
        ("enforce", "off", True),
        ("off", "enforce", False),
    ):
        config.contacts.mode = mode
        for platform in ("whatsapp", "telegram"):
            ok, _ = await manager.set_verdict(
                op="set", path=f"contacts.{platform}.mode", value=override
            )
            assert (
                ok
                and is_allowlisted(config.contacts, platform, Sender(platform, "other")) is allowed
            )
    assert not (
        await manager.set_verdict(op="set", path="messaging.whatsapp.mode", value="dedicated")
    )[0]


def test_strict_and_bounded_frames():
    frame = Frame(
        version=1,
        id=1,
        generation=2,
        permission=3,
        payload=Control(kind="ping", mode="personal", account="self", revision=0),
    )
    for change in (
        {"id": True},
        {"version": 2},
        {"generation": 0},
        {"permission": -1},
        {"payload": {"kind": "other"}},
        {"payload": {"kind": "message", "author": "owner"}},
    ):
        with pytest.raises(ProtocolError):
            Frame.decode(json.dumps(frame.model_dump() | change).encode())
    for field in ("id", "generation", "permission"):
        with pytest.raises(ProtocolError):
            frame.match(frame.model_copy(update={field: 10}))
    for data in (b"", b"{", b"a" * (MAX_FRAME + 1)):
        with pytest.raises(ProtocolError):
            Frame.decode(data)
    with pytest.raises(ProtocolError):
        frame.model_copy(update={"payload": Records(revision=0, value="a" * MAX_FRAME)}).encode()


@pytest.mark.integration
async def test_factory_reloads_one_child_and_drains_commits(linked, config, db):
    connector, fake = linked
    settings = Settings.without_env_file()
    factory = build_messaging_connectors(settings, config, whatsapp=connector)
    assert factory == [connector]
    surfaces = SurfaceFanout(factory)
    manager = ConfigManager(FakeConfigStore(), settings, config)
    manager.wire(
        loop=SimpleNamespace(execute_decision=None, handle_inbound=None),
        surfaces=surfaces,
        whatsapp=connector,
    )
    await asyncio.gather(connector.start(), connector.start())
    await wait(fake.restored)
    path = "messaging.whatsapp.enabled"
    await manager.set(op="set", path=path, value=True)
    assert surfaces.connectors == [connector] and not surfaces.ready_connectors
    assert fake.commands == ["start", "restore", "records"]
    assert not await surfaces.send_to_user("test")
    await manager.set(op="set", path=path, value=False)
    assert fake.closed.is_set() and fake.ack == 1 and not surfaces.connectors
    assert await db.fetchval("SELECT revision FROM whatsapp_links") == 1
    fake.restored.clear()
    await manager.set(op="set", path=path, value=True)
    await wait(fake.restored)
    assert surfaces.connectors == [connector] and fake.commands.count("start") == 2
    assert await connector.disconnect()
    assert fake.commands[-1] == "unlink"
    assert not await db.fetchval("SELECT count(*) FROM whatsapp_links")


@pytest.mark.integration
async def test_overlap_and_handoff(linked, config, db, cipher):
    first, fake = linked
    second_fake = FakeBridge()
    second = wa.WhatsAppConnector(config, db, cipher, transport=lambda: second_fake)
    await first.start()
    await wait(fake.restored)
    old = first._lease.generation
    try:
        await second.start()
        async with asyncio.timeout(3):
            while second.state != "reconnecting":
                await asyncio.sleep(0.005)
        assert not second_fake.started.is_set()
        await first.stop()
        await wait(second_fake.restored)
        assert fake.closed.is_set() and second._lease.generation > old
    finally:
        await second.stop()


@pytest.mark.integration
@pytest.mark.parametrize(
    "fault", ["revoked", "mismatch", "expired", "broken", "stall", "stale", "early", "storage"]
)
async def test_failure_isolation(linked, db, fault, monkeypatch, caplog):
    connector, fake = linked
    monkeypatch.setattr(wa, "REQUEST_TIMEOUT", 0.3)
    sentinel = secrets.token_urlsafe()
    other = FakeSurfaceConnector("telegram")
    surfaces = SurfaceFanout([other, connector])

    async def inject(frame, status):
        if frame.payload.kind == "records":
            if fault == "revoked":
                return Status(state="needs_pairing", capabilities=[], error="revoked")
            if fault == "mismatch":
                return status.model_copy(update={"account": "other"})
            if fault == "early":
                return status.model_copy(update={"state": "ready"})
            if fault == "broken":
                raise BrokenPipeError(sentinel)
            if fault == "stall":
                await asyncio.Event().wait()
            if fault == "expired":
                await db.execute("UPDATE whatsapp_links SET lease_until=clock_timestamp()")
            if fault == "storage":
                monkeypatch.setattr(
                    connector.store, "keys", AsyncMock(side_effect=ConnectionError(sentinel))
                )
            return Save(
                revision=2 if fault == "stale" else 0,
                changes=[Change(namespace="session", ref="peer", value=sentinel)],
            )
        return status

    fake.failure = inject
    await connector.start()
    await wait(fake.restored)
    assert await surfaces.send_to_user("other") == {"telegram": "m1"}
    await wait(fake.closed)
    assert not connector.chat_ready and fake.ack is None
    assert fake.commands.count("records") == 1
    assert sentinel not in caplog.text
    if fault in ("mismatch", "revoked"):
        await asyncio.wait_for(connector._task, 3)
    if fault == "revoked":
        assert not await db.fetchval("SELECT count(*) FROM whatsapp_keys")
    if fault in ("mismatch", "revoked"):
        assert connector.state == "needs_pairing"


@pytest.mark.integration
async def test_missing_runtime_and_offline_disconnect(linked, tmp_path, monkeypatch):
    connector, _ = linked
    connector._transport = transport.PipeTransport
    monkeypatch.setattr(transport, "EXECUTABLE", tmp_path / "missing")
    await connector.start()
    await asyncio.wait_for(connector._task, 3)
    assert connector.problem and not connector.chat_ready
    assert not await connector.disconnect()
    assert await connector.store.claim("personal") is None


@pytest.mark.skipif(sys.platform == "win32", reason="The test child uses a POSIX shebang")
async def test_private_pipes_and_forced_reap(tmp_path, monkeypatch):
    binary = tmp_path / "bridge"
    binary.write_text(f"""#!{sys.executable}
import os,sys,time
assert not os.getenv('AETHER_TOKEN') and not os.getenv('DATABASE_URL')
assert len(sys.argv)==1 and os.getenv('GOMEMLIMIT')=='32MiB'
sys.stdout.buffer.write((9999999).to_bytes(4,'big'))
sys.stdout.flush()
time.sleep(30)
""")
    binary.chmod(0o700)
    monkeypatch.setattr(transport, "EXECUTABLE", binary)
    monkeypatch.setenv("AETHER_TOKEN", secrets.token_urlsafe())
    bridge = transport.PipeTransport()
    await bridge.start()
    child = bridge.process
    try:
        with pytest.raises(ProtocolError):
            await bridge.exchange(
                Frame(
                    version=1,
                    id=1,
                    generation=1,
                    permission=1,
                    payload=Status(state="disconnected", capabilities=[]),
                )
            )
    finally:
        await bridge.close()
    assert child.returncode is not None


@pytest.mark.integration
async def test_broken_pipe_restarts_and_lease_loss_reaps(linked, monkeypatch):
    connector, first = linked
    second = FakeBridge()
    bridges = iter((first, second))
    connector._transport = lambda: next(bridges)
    first.failure = AsyncMock(side_effect=BrokenPipeError)
    monkeypatch.setattr(wa, "PING_INTERVAL", 0.01)
    monkeypatch.setattr(wa, "RENEW_INTERVAL", 0)
    connector.store.renew = AsyncMock(side_effect=ConnectionError)
    await connector.start()
    await wait(first.closed)
    await wait(second.restored)
    await wait(second.closed)
    connector.store.renew.assert_awaited_once()
    assert not connector.chat_ready and "ping" not in second.commands


@pytest.mark.integration
async def test_no_link_never_spawns(config, db, cipher):
    fake = FakeBridge()
    connector = wa.WhatsAppConnector(config, db, cipher, transport=lambda: fake)
    await connector.start()
    await asyncio.wait_for(connector._task, 3)
    assert connector.state == "disconnected" and not fake.started.is_set()
    await connector.stop()
