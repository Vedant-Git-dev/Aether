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


@pytest.mark.parametrize(
    "status,code,label",
    [
        ("refused", "expired", "expired before sending"),
        ("refused", "stale", "canceled before sending"),
        ("refused", "denied", "was refused"),
        ("uncertain", "unconfirmed", "didn't confirm"),
        ("partial", "partial_write", "unconfirmed"),
    ],
)
def test_panel_delivery_outcomes(status, code, label):
    from aether.agent.tools import plain_outcome
    from aether.agent.traces import panel_payload

    for name in ("whatsapp__send", "whatsapp.send", "send_whatsapp"):
        row = {
            "tool": name,
            "status": status,
            "error": {"code": code},
            "params": {"recipient": "123@g.us"},
            "result": "private",
        }
        view = panel_payload(row, "en")
        assert view["is_error"] and view["plain_result"] and label in view["result"]
        assert label in plain_outcome(name, row["params"], "action_" + status, row)
        assert "private" not in str(view) and "@g.us" not in str(view)
        assert "error" not in view


def test_missing_bridge_does_not_start_on_status(tmp_path, monkeypatch, cipher):
    monkeypatch.setattr(transport, "EXECUTABLE", tmp_path / "missing")
    connector = wa.WhatsAppConnector(AppConfig(), None, cipher)
    status = connector.summary()
    assert "Reinstall" in status["problem"]
    assert not status["ready"] and not status["pairing_available"]
    assert connector._task is None


def test_installed_bridge_offers_pairing_without_starting(tmp_path, monkeypatch, cipher):
    binary = tmp_path / "whatsapp-bridge"
    binary.touch(mode=0o755)
    monkeypatch.setattr(transport, "EXECUTABLE", binary)
    connector = wa.WhatsAppConnector(AppConfig(), None, cipher)
    status = connector.summary()
    assert status["pairing_available"] and not status["ready"] and not status["problem"]
    assert connector._task is None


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
async def test_overlap_and_handoff(linked, config, db, cipher, caplog):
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
        assert "previous WhatsApp connection" in second.problem
        assert "connection interrupted" not in caplog.text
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
@pytest.mark.parametrize("invalid", [False, True])
async def test_missing_runtime_and_offline_disconnect(linked, tmp_path, monkeypatch, invalid):
    connector, _ = linked
    connector._transport = transport.PipeTransport
    binary = tmp_path / "bridge"
    if invalid:
        binary.write_bytes(b"invalid executable")
        binary.chmod(0o700)
    monkeypatch.setattr(transport, "EXECUTABLE", binary)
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
async def test_retry_delay_resets_after_healthy_ping(linked, monkeypatch):
    connector, fake = linked
    monkeypatch.setattr(wa, "PING_INTERVAL", 0)
    delays = []

    async def interrupt(request, status):
        if request.payload.kind == "ping":
            if len(delays) == 7 and fake.commands[-2] != "ping":
                return status
            return Status(state="reconnecting", error="temporary", capabilities=["restore"])
        return status

    async def record_delay(seconds):
        delays.append(seconds)
        if len(delays) == 8:
            connector._stop.set()

    fake.failure = interrupt
    connector._wait = record_delay
    await connector.start()
    await asyncio.wait_for(connector._task, 5)
    assert delays == [1, 2, 4, 8, 16, 30, 30, 1]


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


def test_exact_conversation_access():
    from aether.config import ContactRule
    from aether.connectors.whatsapp.access import Access, group_key, snapshot, verified
    from aether.connectors.whatsapp.protocol import Conversation, Directory, Group
    from aether.memory.entities import normalize_handle

    account = "12025550100@s.whatsapp.net"
    chat = "12025550101@s.whatsapp.net"
    foreign = "442025550101@s.whatsapp.net"
    contacts = AppConfig().contacts
    contacts.mode = "enforce"
    contacts.allowlist = [ContactRule(handle="+1 (202) 555-0101")]
    contacts.whatsapp.allowlist = [
        ContactRule(platform="whatsapp", handle=group_key(account, "1@g.us"))
    ]
    binding = Binding(
        account=account,
        mode="personal",
        owner=account,
        destination=account,
        permission=3,
        mapping_revision=0,
        confirmed=True,
    )
    directory = Directory(
        account=account,
        groups=[Group(jid=f"{i}@g.us", name="Friends") for i in (1, 2)],
        aliases={"+12025550101": [chat, "11@lid"]},
    )
    dedicated = binding.model_copy(update={"mode": "dedicated", "owner": chat, "destination": chat})
    assert "11@lid" in snapshot(dedicated, AppConfig().contacts, directory).direct
    assert not verified(directory)[chat].established
    access = Access(snapshot(binding, contacts, directory), 1, 3)

    def allows(jid, kind="direct", owner=account, revision=3):
        return access.allows(Conversation(account=owner, chat=jid, chat_type=kind), 1, revision)

    assert allows(chat) and allows("11@lid") and allows("1@g.us", "group")
    assert not allows(foreign) and not allows("12@lid") and not allows("2@g.us", "group")
    assert not allows(chat, owner=foreign) and not allows(chat, revision=2)
    assert not allows("1@g.us") and not allows(chat, "group") and not allows(account, "self")
    assert normalize_handle("whatsapp", chat) != normalize_handle("whatsapp", foreign)
    assert normalize_handle("whatsapp", chat) == normalize_handle("whatsapp", "+1 202 555 0101")
    assert not is_allowlisted(contacts, "whatsapp", None)
    assert not is_allowlisted(contacts, "whatsapp", Sender("whatsapp", foreign))
    assert is_allowlisted(contacts, "whatsapp", Sender("whatsapp", chat))
    contacts.whatsapp.allowlist.append(ContactRule(platform="whatsapp", handle="+12025550100"))
    directory.aliases["+12025550100"] = [account, "13@lid"]
    assert "13@lid" not in snapshot(binding, contacts, directory).direct
    directory.aliases["+442025550101"] = [foreign, "11@lid"]
    with pytest.raises(ProtocolError):
        snapshot(binding, contacts, directory)
    directory.aliases.clear()
    contacts.whatsapp.mode = "off"
    access = Access(snapshot(binding, contacts, directory), 1, 3)
    assert allows(foreign) and allows("2@g.us", "group") and not allows("9@g.us", "group")
    access.active = False
    assert not allows(foreign)


@pytest.mark.parametrize("fault", ["owner", "missing_device", "early_device"])
async def test_personal_pairing_rejects_invalid_confirmation(config, cipher, fault):
    from e2e.dev_server import PairBridge, PanelSession

    class InvalidBridge(PairBridge):
        async def exchange(self, frame):
            response = await super().exchange(frame)
            if frame.payload.kind == "confirm":
                change = {"owner": self.owner} if fault == "owner" else {"device": ""}
            elif frame.payload.kind == "observe" and fault == "early_device":
                change = {"device": "synthetic"}
            else:
                return response
            return response.model_copy(
                update={"payload": response.payload.model_copy(update=change)}
            )

    connector = wa.WhatsAppConnector(config, None, cipher, transport=InvalidBridge)
    connector.store = PanelSession()
    pairing = connector.pairing
    attempt = await pairing.start("personal", "")
    args = attempt["attempt"], attempt["secret"]
    if fault != "early_device":
        await pairing.step(*args, "poll")
    with pytest.raises(ProtocolError):
        await pairing.step(*args, "poll" if fault == "early_device" else "confirm")
    assert not await connector.store.linked()
    await connector.stop()


async def test_pairing_cancellation_expiry_and_attempt_limit(config, cipher):
    from e2e.dev_server import PairBridge, PanelSession

    from aether.connectors.whatsapp.pairing import PairError

    bridge = PairBridge()
    connector = wa.WhatsAppConnector(config, None, cipher, transport=lambda: bridge)
    connector.store = PanelSession()
    pairing = connector.pairing

    async def begin():
        result = await pairing.start("personal", "")
        return result["attempt"], result["secret"]

    first = await begin()
    await pairing.step(*first, "cancel")
    second = await begin()
    with pytest.raises(PairError):
        await pairing.step(*first, "poll")
    pairing.attempt.deadline = 0
    with pytest.raises(PairError):
        await pairing.step(*second, "poll")
    result = await pairing.start("dedicated", "+12025550101")
    last = result["attempt"], result["secret"]
    await pairing.step(*last, "poll")
    await pairing.step(*last, "confirm")
    bridge.invalid = {"code": "incorrect"}
    for _ in range(4):
        await pairing.step(*last, "poll")
    with pytest.raises(PairError):
        await pairing.step(*last, "poll")
    with pytest.raises(PairError):
        await begin()
    assert not await connector.store.linked()
    await connector.stop()


@pytest.mark.integration
async def test_revoke_during_scope_update_and_reject_bad_ack(config, db, cipher):
    from e2e.dev_server import PairBridge

    gate = asyncio.Event()
    release = asyncio.Event()

    class DelayedBridge(PairBridge):
        block = False

        async def exchange(self, request):
            frame = await super().exchange(request)
            if self.block and request.payload.kind == "scope":
                gate.set()
                await release.wait()
                return frame.model_copy(update={"permission": frame.permission - 1})
            return frame

    bridge = DelayedBridge()
    wa_link = wa.WhatsAppConnector(config, db, cipher, transport=lambda: bridge)
    binding = Binding(
        account=bridge.account,
        mode="personal",
        owner=bridge.account,
        destination=bridge.account,
        permission=0,
        mapping_revision=0,
        confirmed=True,
    )
    await wa_link.store.bind(binding, secrets.token_urlsafe())
    await wa_link.resume_link()
    try:
        prior = wa_link.access
        assert prior and prior.active
        bridge.block = True
        config.contacts.mode = "enforce"
        pending = asyncio.create_task(wa_link.refresh_scope())
        await wait(gate)
        assert not prior.active and not wa_link.access
        release.set()
        with pytest.raises(ProtocolError):
            await pending
        assert not wa_link.access
    finally:
        release.set()
        await wa_link.stop()


@pytest.mark.integration
async def test_whatsapp_entities_do_not_merge_similar_names(db, cipher):
    from aether.memory.entities import Entities

    judge = AsyncMock()
    entities = Entities(db, cipher, AsyncMock(), judge)
    first = await entities.resolve("whatsapp", "+12025550101", "Sam")
    second = await entities.resolve("whatsapp", "+442025550101", "Sam")
    assert first.id != second.id
    assert (await entities.resolve_exact("whatsapp", "12025550101@s.whatsapp.net")).id == first.id
    assert not judge.mock_calls
