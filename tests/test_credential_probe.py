"""The live check a pasted credential passes: which check each name uses,
what a refusal says, and that a name with no check is not probed at all."""

from __future__ import annotations

from aether import credential_probe
from aether.settings_catalog import credential_for
from aether.setup import validation


async def test_a_provider_key_is_checked_against_its_own_provider(monkeypatch) -> None:
    seen: list[tuple[str, str]] = []

    def model_key_error(provider: str, key: str, base_url: str | None = None) -> str | None:
        seen.append((provider, key))
        return "the key could not be verified."

    monkeypatch.setattr(validation, "model_key_error", model_key_error)
    spec = credential_for("GROQ_API_KEY")
    assert await credential_probe.probe_credential(spec, "gsk-pasted") == (
        "the key could not be verified."
    )
    assert seen == [("groq", "gsk-pasted")]


async def test_the_bot_tokens_are_checked_by_their_own_endpoint(monkeypatch) -> None:
    monkeypatch.setattr(
        validation, "telegram_token_error", lambda value: "Telegram rejected the bot token."
    )
    monkeypatch.setattr(
        validation, "discord_token_error", lambda value: "Discord rejected the bot token."
    )
    telegram = credential_for("TELEGRAM_BOT_TOKEN")
    discord = credential_for("DISCORD_BOT_TOKEN")
    assert await credential_probe.probe_credential(telegram, "bad") == (
        "Telegram rejected the bot token."
    )
    assert await credential_probe.probe_credential(discord, "bad") == (
        "Discord rejected the bot token."
    )


async def test_a_name_with_no_check_is_not_probed(monkeypatch) -> None:
    # an id only its own account can confirm is stored as pasted, and the
    # catalog is what decides that — not a branch in the probe
    def explode(*args: object) -> str | None:
        raise AssertionError("a name with no check was probed")

    monkeypatch.setattr(validation, "model_key_error", explode)
    monkeypatch.setattr(validation, "telegram_token_error", explode)
    for name in ("VERCEL_TEAM_ID", "MODAL_TOKEN_ID"):
        spec = credential_for(name)
        assert spec is not None and spec.probe == ""
        assert await credential_probe.probe_credential(spec, "x") is None
