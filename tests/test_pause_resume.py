"""Chat can report the background worker state. Changes belong in the panel."""

from __future__ import annotations

from fakes import FakeConfigManager, FakeProvider
from test_agent_loop import LoopKit, _msg

from aether.config import AppConfig, ProactiveConfig

PAUSED = "the background worker is already off. You can resume it in the panel."
RUNNING = "the background worker is already running. You can pause it in the panel."
UNWIRED = (
    "config management isn't wired on this instance, so there's no background worker to switch."
)


async def test_pause_when_already_off_answers_honestly() -> None:
    provider = FakeProvider([])  # any LLM call in a command test is a bug
    manager = FakeConfigManager()
    kit = LoopKit(provider, config_manager=manager)  # enabled=False by default
    kit.loop.submit_message(_msg("/pause"))
    await kit.loop._tick()

    assert kit.connector.sent == [PAUSED]
    assert manager.set_calls == []  # nothing to write — the state was already true
    assert provider.calls == []
    assert kit.events.ingested == []


async def test_pause_and_resume_direct_changes_to_the_panel() -> None:
    for command, enabled in (("/pause", True), ("/resume", False)):
        provider = FakeProvider([])
        manager = FakeConfigManager()
        config = AppConfig(proactive=ProactiveConfig(enabled=enabled))
        kit = LoopKit(provider, config_manager=manager, config=config)
        kit.loop.submit_message(_msg(command))
        await kit.loop._tick()
        assert not manager.set_calls and not kit.approvals.created
        assert "panel" in kit.connector.sent[-1]
        assert kit.audit.entries[-1]["decision"] == "deny"
        assert not provider.calls and not kit.events.ingested


async def test_resume_when_already_running_answers_honestly() -> None:
    provider = FakeProvider([])
    manager = FakeConfigManager()
    config = AppConfig(proactive=ProactiveConfig(enabled=True))
    kit = LoopKit(provider, config_manager=manager, config=config)
    kit.loop.submit_message(_msg("/resume"))
    await kit.loop._tick()

    assert kit.connector.sent == [RUNNING]
    assert manager.set_calls == []
    assert provider.calls == []


async def test_without_a_config_manager_there_is_nothing_to_switch() -> None:
    provider = FakeProvider([])
    kit = LoopKit(provider)  # no config manager wired — the honest reply
    kit.loop.submit_message(_msg("/pause"))
    await kit.loop._tick()

    assert kit.connector.sent == [UNWIRED]
    assert provider.calls == []
    assert kit.events.ingested == []
