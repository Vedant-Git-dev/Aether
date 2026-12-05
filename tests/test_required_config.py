"""Checks for explicit configuration validation and deployment setup."""

from __future__ import annotations

from rich.console import Console

from aether.config import AppConfig, Settings
from aether.config_validation import (
    is_placeholder,
    normalize_database_url,
    startup_problems,
)
from aether.setup.capabilities import Glyphs
from aether.setup.plan import SetupPlan
from aether.setup.prompts import UI
from aether.setup.stages import SetupContext
from aether.setup.wizard import required_errors

UNICODE = Glyphs(selected="●", unselected="○", pointer="❯", unicode=True)


def _settings(**values) -> Settings:
    base = {
        "database_url": "postgresql://x",
        "encryption_key": "a2V5",
        "api_token": "token",
        "anthropic_api_key": "sk-test",
    }
    base.update(values)
    return Settings.without_env_file(**base)


def _config(**overrides) -> AppConfig:
    """A complete config — the model named, since nothing names one by default."""
    llm = {"model": "claude-opus-5", **overrides.pop("llm", {})}
    return AppConfig(llm=llm, **overrides)


def _ctx(plan: SetupPlan | None = None, secrets: dict[str, str] | None = None) -> SetupContext:
    return SetupContext(
        plan=plan or SetupPlan(),
        secrets=dict(secrets or {}),
        ui=UI(console=Console(record=True, no_color=True), glyphs=UNICODE, color=False),
    )


def test_placeholders_and_blank_are_missing() -> None:
    for value in ("", "   ", "change-me", "CHANGEME", "your_key_here", "<your-key>", "{{token}}"):
        assert is_placeholder(value), value
    for value in ("sk-real-key", "123456:abc", "https://example.test/x"):
        assert not is_placeholder(value), value


def test_libpq_only_query_options_are_dropped() -> None:
    url = (
        "postgresql://user:pass@db.example:5432/aether"
        "?sslmode=require&channel_binding=require&connect_timeout=10&pgbouncer=true"
    )
    normalized = normalize_database_url(url)
    assert "channel_binding" not in normalized
    assert "connect_timeout" not in normalized
    assert "pgbouncer" not in normalized
    assert "sslmode=require" in normalized
    assert normalized.startswith("postgresql://user:pass@db.example:5432/aether")
    plain = "postgresql://user:pass@db.example:5432/aether"
    assert normalize_database_url(plain) == plain
    # a Unix-socket URL keeps its triple slash when a query option is dropped
    assert (
        normalize_database_url("postgresql:///aether?channel_binding=require")
        == "postgresql:///aether"
    )


def test_a_missing_driver_is_reported_not_skipped(monkeypatch) -> None:
    from aether.setup import validation

    monkeypatch.setattr(validation, "_installed", lambda *modules: False)
    validation.use_network(True)
    message = validation.database_error("postgresql://u:p@127.0.0.1:1/db")
    assert message is not None and "asyncpg" in message


def test_a_rate_limited_key_is_accepted(monkeypatch) -> None:
    from aether.setup import validation

    def boom(*args, **kwargs):
        raise RuntimeError("429 RESOURCE_EXHAUSTED quota")

    monkeypatch.setattr(validation, "_installed", lambda *modules: True)
    monkeypatch.setattr(validation, "_probe_embedding", boom)
    validation.use_network(True)
    assert validation.embedding_key_error("k", "gemini-embedding-001") is None


def test_a_rejected_key_reports_the_reason(monkeypatch) -> None:
    from aether.setup import validation

    def boom(*args, **kwargs):
        raise RuntimeError("400 INVALID_ARGUMENT API key not valid")

    monkeypatch.setattr(validation, "_installed", lambda *modules: True)
    monkeypatch.setattr(validation, "_probe_embedding", boom)
    validation.use_network(True)
    message = validation.embedding_key_error("k", "gemini-embedding-001")
    assert message is not None and "API key not valid" in message


def test_minimal_valid_config_has_no_problems() -> None:
    assert startup_problems(_settings(), _config()) == []


def test_missing_core_values_are_listed_together() -> None:
    settings = _settings(
        database_url="",
        encryption_key="",
        api_token="change-me",
        anthropic_api_key="",
    )
    joined = " ".join(startup_problems(settings, AppConfig()))
    for name in ("DATABASE_URL", "ANTHROPIC_API_KEY"):
        assert name in joined


def test_memory_search_on_requires_the_gemini_key() -> None:
    config = AppConfig(llm={"embedding_model": "gemini-embedding-001"})
    joined = " ".join(startup_problems(_settings(), config))
    assert "GEMINI_API_KEY" in joined


def test_memory_search_off_needs_no_gemini_key() -> None:
    config = _config(llm={"embedding_model": "off"})
    assert startup_problems(_settings(), config) == []


def test_enabled_channel_requires_its_token() -> None:
    config = AppConfig(messaging={"telegram": {"enabled": True}})
    joined = " ".join(startup_problems(_settings(), config))
    assert "TELEGRAM_BOT_TOKEN" in joined


def test_ollama_needs_no_provider_key() -> None:
    config = AppConfig(llm={"provider": "ollama", "model": "llama3"})
    settings = _settings(anthropic_api_key="")
    assert startup_problems(settings, config) == []


def test_non_interactive_reports_every_missing_answer() -> None:
    plan = SetupPlan(channels=[], semantic_memory=True)
    joined = " ".join(required_errors(_ctx(plan, {})))
    for needle in ("DATABASE_URL", "AETHER_VAULT_REQUEST_SIGNING_KEY", "Telegram or Discord"):
        assert needle in joined


def test_complete_answers_have_no_problems() -> None:
    plan = SetupPlan(
        channels=["telegram"],
        semantic_memory=False,
        llm_provider="anthropic",
        llm_model="claude-opus-5",
    )
    ctx = _ctx(
        plan,
        {
            "DATABASE_URL": "postgresql://x",
            "AETHER_VAULT_REQUEST_SIGNING_KEY": "request-signer",
            "ANTHROPIC_KEY": "sk-test",
            "TELEGRAM_BOT_TOKEN": "123:abc",
            "TELEGRAM_INGRESS_OWNERS": "[1234]",
        },
    )
    assert required_errors(ctx) == []


def test_render_target_requires_the_render_key() -> None:
    plan = SetupPlan(
        setup_target="render",
        channels=["telegram"],
        semantic_memory=False,
        llm_provider="ollama",
        llm_model="llama3",
    )
    ctx = _ctx(
        plan,
        {
            "DATABASE_URL": "postgresql://x",
            "AETHER_VAULT_REQUEST_SIGNING_KEY": "request-signer",
            "TELEGRAM_TOKEN": "123:abc",
        },
    )
    assert any("RENDER_API_KEY" in problem for problem in required_errors(ctx))


def test_a_placeholder_answer_is_refused() -> None:
    plan = SetupPlan(
        channels=["telegram"],
        semantic_memory=False,
        llm_provider="anthropic",
        llm_model="claude-opus-5",
    )
    ctx = _ctx(
        plan,
        {
            "DATABASE_URL": "change-me",
            "ANTHROPIC_KEY": "sk-test",
            "TELEGRAM_TOKEN": "123:abc",
        },
    )
    assert any("DATABASE_URL" in problem for problem in required_errors(ctx))


def test_a_config_without_a_model_says_so() -> None:
    # the honest state before a model is chosen from the live catalog
    joined = " ".join(startup_problems(_settings(), AppConfig()))
    assert "llm.model is empty" in joined
