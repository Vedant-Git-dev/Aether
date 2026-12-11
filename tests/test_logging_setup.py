"""The access-log scrub, machine-checked: the token rides the query string
in the places a browser can't send headers (the WebSocket handshake) and
in any curl pasted by hand — the value must never reach a log handler."""

from __future__ import annotations

import logging

from aether.logging_setup import _NoTokensInLogs, configure_logging


def _access_log_filters() -> int:
    return sum(isinstance(f, _NoTokensInLogs) for f in logging.getLogger("uvicorn.access").filters)


def test_the_token_never_reaches_a_handler(caplog) -> None:
    configure_logging()
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        # uvicorn's own access-log shape: the whole request line, query
        # string included, arrives as format args on the record
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            *("127.0.0.1", "GET", "/api/traces?token=sekrit", "1.1", 200),
        )
    assert "sekrit" not in caplog.text
    assert "token=***" in caplog.text


def test_a_token_logged_mid_query_stops_at_the_ampersand(caplog) -> None:
    configure_logging()
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info(
            "WebSocket /ws/chat?token=sekrit&other=1 connected"
        )
    assert "sekrit" not in caplog.text
    assert "token=***&other=1" in caplog.text


def test_lines_without_a_token_pass_through_untouched(caplog) -> None:
    configure_logging()
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            *("127.0.0.1", "GET", "/api/health", "1.1", 200),
        )
    assert "GET /api/health" in caplog.text


def test_a_sign_in_return_and_a_file_search_never_log_their_query(caplog) -> None:
    configure_logging()
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            *(
                "127.0.0.1",
                "GET",
                "/api/oauth/google/callback?code=4/0AY0e&state=0123456789abcdef",
                "1.1",
                303,
            ),
        )
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            *("127.0.0.1", "POST", "/api/providers/drive/files?query=synthetic-marker", "1.1", 200),
        )
    assert "4/0AY0e" not in caplog.text
    assert "0123456789abcdef" not in caplog.text
    assert "synthetic-marker" not in caplog.text
    assert "/api/oauth/google/callback" in caplog.text
    assert "/api/providers/drive/files" in caplog.text


def test_installing_twice_stacks_no_second_filter() -> None:
    configure_logging()
    before = _access_log_filters()
    configure_logging()  # the serve loop calls this again on every restart
    assert _access_log_filters() == before == 1


# -- the content safety net -------------------------------------------------


def _scrubbed(msg: object, args: object = ()) -> str:
    record = logging.LogRecord("aether", logging.INFO, __file__, 1, msg, args, None)
    _NoTokensInLogs().filter(record)
    return record.getMessage()


def test_addresses_links_and_files_never_reach_a_log() -> None:
    out = _scrubbed(
        "mail from %s about %s, reachable at %s",
        ("friend@example.com", "invoice.pdf", "mailto:friend@example.com"),
    )
    assert "friend@example.com" not in out
    assert "invoice.pdf" not in out
    assert "[address]" in out
    assert "[file]" in out


def test_home_paths_and_snippets_never_reach_a_log() -> None:
    out = _scrubbed(
        "wrote %s and said %s",
        ("/home/vedant/notes.txt", '"the subject line runs long enough to count"'),
    )
    assert "/home/vedant" not in out
    assert "the subject line runs long enough" not in out
    assert "[home]" in out
    assert "[text]" in out


def test_ids_and_counts_pass_through_the_scrubber() -> None:
    out = _scrubbed("event %d scored %.1f for %s", (42, 7.5, "gmail"))
    assert out == "event 42 scored 7.5 for gmail"


def test_telegram_ids_and_bot_urls_never_reach_a_log() -> None:
    out = _scrubbed(
        "telegram chat=%s handle=%s chat_id=%s ref %s",
        (
            "8977329495",
            "id:8977329495",
            "-1001234567890",
            "https://api.telegram.org/bot123:SEC/getMe",
        ),
    )
    for sensitive in ("8977329495", "id:8977329495", "-1001234567890", "123:SEC"):
        assert sensitive not in out
    assert "api.telegram.org/bot***" in out


async def test_telegram_connector_inbound_never_logs_chat_id(caplog) -> None:
    from types import SimpleNamespace

    from aether.connectors.telegram import TelegramConnector

    sent_msgs = []

    async def on_inbound(msg):
        sent_msgs.append(msg)

    connector = TelegramConnector(token="123:secret", enabled=True, on_inbound=on_inbound)
    user = SimpleNamespace(id=8977329495, username=None)
    message = SimpleNamespace(
        chat_id=8977329495,
        message_id=55,
        text="hello",
        caption=None,
        reply_to_message=None,
        photo=None,
        document=None,
        voice=None,
        video_note=None,
        video=None,
        audio=None,
    )
    update = SimpleNamespace(update_id=1, effective_message=message, effective_user=user)
    with caplog.at_level(logging.INFO, logger="aether.connectors.telegram"):
        await connector._on_message(update, None)
    assert len(sent_msgs) == 1
    assert "8977329495" not in caplog.text


async def test_provider_sdk_logs_cannot_emit_capture_secrets_at_debug(caplog, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    from telegram import Bot, User
    from telegram.request import HTTPXRequest

    token = "123456:synthetic-credential"
    incoming = "pvt-note"
    payload = {
        "ok": True,
        "result": [
            {
                "update_id": 17,
                "message": {
                    "message_id": 1,
                    "date": 0,
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42, "first_name": "Fixture", "is_bot": False},
                    "text": incoming,
                },
            }
        ],
    }
    monkeypatch.setenv("AETHER_LOG_LEVEL", "DEBUG")
    with caplog.at_level(logging.DEBUG):
        configure_logging()
        request = HTTPXRequest()
        monkeypatch.setattr(
            HTTPXRequest, "do_request", AsyncMock(return_value=(200, json.dumps(payload).encode()))
        )
        bot = Bot(token, request=request, get_updates_request=request)
        monkeypatch.setattr(Bot, "bot", property(lambda _: User(7, "Fixture bot", True)))
        [update] = await bot.get_updates()
        assert update.message.text == incoming
        logging.getLogger("discord.http").debug("GET returned %s", {"content": incoming})
        logging.getLogger("aether.test").debug("Capture debug is enabled.")
        await request.shutdown()

    assert "Capture debug is enabled." in caplog.text
    assert all(
        value not in record.getMessage() for record in caplog.records for value in (incoming, token)
    )


async def test_unprovisioned_provider_capture_fails_before_contacting_storage(monkeypatch):
    import pytest

    from aether import main
    from aether.config import Settings

    async def forbidden(*args, **kwargs):
        pytest.fail("startup reached storage without an ingress identity key")

    monkeypatch.setattr(main, "create_pool", forbidden)
    app = main.create_app(
        settings=Settings.without_env_file(
            database_url="postgresql:///fixture",
            telegram_bot_token="123456:synthetic-credential",
            telegram_ingress_owners=frozenset({42}),
        )
    )
    with pytest.raises(main.StartupError, match="AETHER_VAULT_INGRESS_IDENTITY_KEY"):
        async with app.router.lifespan_context(app):
            pytest.fail("provider capture started without an ingress identity key")


def test_serving_formatter_projects_only_safe_fields():
    from aether.logging_setup import ServingLogFormatter

    try:
        raise RuntimeError("synthetic response body")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            "httpx",
            logging.ERROR,
            __file__,
            1,
            "GET %s",
            ("https://user:secret@example.test/path?query=marker",),
            sys.exc_info(),
        )
    record.stack_info = "synthetic stack locals"
    record.authorization = "Bearer marker"
    out = ServingLogFormatter().format(record)
    assert "ERROR" in out
    assert "httpx" in out
    for marker in ("secret", "marker", "synthetic", "example.test"):
        assert marker not in out


def test_serving_formatter_only_prints_numeric_panel_timings():
    from aether.logging_setup import PANEL_TIMING, ServingLogFormatter

    def render(args):
        record = logging.LogRecord(
            "aether.vault.work", logging.INFO, "", 1, PANEL_TIMING, args, None
        )
        return ServingLogFormatter().format(record)

    assert "admission_ms=10 grant_ms=20 read_ms=30 grant_received=True" in render(
        (10, 20, 30, True)
    )
    assert "private-text" not in render(("private-text", 20, 30, True))


def test_serving_formatter_only_prints_safe_model_failure_categories():
    from aether.logging_setup import BOT_MODEL_FAILURE, ServingLogFormatter

    def render(args):
        record = logging.LogRecord(
            "aether.vault.chat", logging.WARNING, "", 1, BOT_MODEL_FAILURE, args, None
        )
        return ServingLogFormatter().format(record)

    assert "reason=response_empty, completed_calls=0" in render(("response_empty", 0))
    assert "private-text" not in render(("private-text", 0))
    assert "private-text" not in render(("response_empty", "private-text"))


def test_invalid_serving_config_never_prints_rejected_value(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    marker = "synthetic-private-startup-marker"
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PORT": marker,
    }
    result = subprocess.run(
        [sys.executable, "-c", "from aether.main import main; main()"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert marker not in result.stdout + result.stderr
    assert "Serving startup failed." in result.stderr
