"""Logging configuration for Aether.

Two safety nets run on every record before a handler sees it: secrets never
ride a URL into the access log, and user content — addresses, contact links,
home paths, filenames and quoted snippets — is rewritten even if a log line
somehow carries it. The code is written to log ids and counts only; the
scrubber is the belt to that suspenders.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from typing import Any

from .llm.failures import PROVIDER_FAILURE_KINDS

# any token riding a URL — the WebSocket handshake (browsers can't set
# headers there), a curl pasted by hand — matches this; the value never
# reaches a handler
_TOKEN_IN_URL = re.compile(r"(?i)(token=)[^&\s\"']+")
_TELEGRAM_BOT_URL = re.compile(r"(?i)(https?://api\.telegram\.org/bot)[^/\s\"']+")
_TELEGRAM_ID_HANDLE = re.compile(r"(?<![A-Za-z0-9_])id:-?\d+\b", re.IGNORECASE)
_CHAT_ID_LOG = re.compile(r"(?i)\b((?:chat(?:_id|_ref)?|(?:user|provider)_id)\s*[=:]\s*)-?\d+\b")
_CHAT_WORD_ID = re.compile(r"(?i)\bchat\s+-?\d{5,}\b")

# user content that must never appear in a log line. These are deliberately
# broad: a false positive costs a redacted word, a false negative leaks the
# user's world into a log sink.
_CONTACT_LINK = re.compile(r"(?i)\b(?:mailto|tel):\S+")
_EMAIL = re.compile(r"(?i)\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_HOME_PATH = re.compile(r"(?i)(?:/home/|/Users/)[^\s\"']+|[A-Za-z]:\\Users\\[^\s\"']+")
_FILENAME = re.compile(
    r"(?i)\b[\w][\w .\-]{0,60}\.(?:pdf|docx?|xlsx?|pptx?|csv|tsv|txt|md|png|jpe?g|gif|webp|svg"
    r"|mp4|mov|avi|mkv|mp3|wav|m4a|ogg|zip|tar|gz)\b"
)
_SNIPPET = re.compile(r'"[^"\n]{25,}"|\'[^\'\n]{25,}\'')

# A sign-in return carries a one-use code and state; a file search carries the
# owner's text. Neither belongs in an access line, whole or in part.
_SENSITIVE_QUERY_PATHS = ("/api/oauth/", "/api/providers/drive/")

_SERVING_LEVELS = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}
_SERVING_EVENTS = {
    "Started server process [%d]",
    "Waiting for application startup.",
    "Application startup complete.",
    "Application startup failed. Exiting.",
    "Application shutdown complete.",
    "Serving startup failed.",
    "unhandled private request error",
    "Could not send a vault wake hint.",
    "A provider capture worker stopped unexpectedly.",
    "Bot reply timed out waiting for the model.",
}
PANEL_TIMING = "Panel admission_ms=%d grant_ms=%d read_ms=%d grant_received=%s"
BOT_MODEL_FAILURE = "Bot model request failed (reason=%s, completed_calls=%d)."


class ServingLogFormatter(logging.Formatter):
    """Project standard record metadata without formatting untrusted fields."""

    def format(self, record: logging.LogRecord) -> str:
        root = record.name.partition(".")[0]
        source = root if root in {"aether", "uvicorn", "httpx", "asyncpg"} else "dependency"
        level = _SERVING_LEVELS.get(record.levelno, "OTHER")
        header = f"{self.formatTime(record)} {level} {source}"
        if (
            record.name == "aether.vault.work"
            and record.msg == PANEL_TIMING
            and isinstance(record.args, tuple)
            and len(record.args) == 4
            and all(type(value) is int for value in record.args[:3])
            and type(record.args[3]) is bool
        ):
            return f"{header} {record.getMessage()}"
        if (
            record.name == "aether.vault.chat"
            and record.msg == BOT_MODEL_FAILURE
            and isinstance(record.args, tuple)
            and len(record.args) == 2
            and type(record.args[0]) is str
            and record.args[0] in PROVIDER_FAILURE_KINDS
            and type(record.args[1]) is int
        ):
            return f"{header} {record.getMessage()}"
        if isinstance(record.msg, str) and record.msg in _SERVING_EVENTS:
            return f"{header} {record.msg.partition(' [')[0]}"
        return header


def configure_serving_logging() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ServingLogFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for logger in logging.Logger.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.handlers.clear()
            logger.propagate = True


class _NoTokensInLogs(logging.Filter):
    """Rewrites tokens in URLs and user content on the record itself, before
    any handler sees it. The name predates the content scrub; the token job
    is the original one, and both live here because they share the walk."""

    # walks whatever shape a logger put in msg/args — the scrub returns the
    # same structure with every value rewritten
    def _scrub_telegram(self, text: str) -> str:
        text = _TELEGRAM_BOT_URL.sub(r"\1***", text)
        text = _TELEGRAM_ID_HANDLE.sub("[telegram-id]", text)
        text = _CHAT_ID_LOG.sub(r"\1[redacted]", text)
        return _CHAT_WORD_ID.sub("chat [redacted]", text)

    def _scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            if "?" in value and value.startswith(_SENSITIVE_QUERY_PATHS):
                value = value.split("?", 1)[0]
            value = _TOKEN_IN_URL.sub(r"\1***", value)
            value = self._scrub_telegram(value)
            value = _CONTACT_LINK.sub("[contact]", value)
            value = _EMAIL.sub("[address]", value)
            value = _HOME_PATH.sub("[home]", value)
            return _FILENAME.sub("[file]", _SNIPPET.sub("[text]", value))
        if isinstance(value, dict):
            return {k: self._scrub(v) for k, v in value.items()}
        if isinstance(value, tuple):
            return tuple(self._scrub(v) for v in value)
        if isinstance(value, list):
            return [self._scrub(v) for v in value]
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._scrub(record.msg)
        record.args = self._scrub(record.args)
        if record.args and isinstance(record.msg, str):
            try:
                formatted = record.msg % record.args
            except (TypeError, ValueError):
                pass
            else:
                scrubbed = self._scrub_telegram(formatted)
                if scrubbed != formatted:
                    record.msg = scrubbed
                    record.args = None
        return True


def _redact_tokens_from_access_log() -> None:
    """Idempotent — the serve loop rebuilds the app on every chat-made
    restart, and each pass must not stack another filter."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _NoTokensInLogs) for f in access.filters):
        access.addFilter(_NoTokensInLogs())


def _redact_content_from_handlers() -> None:
    """The same scrub on the root handlers, so a record from any logger that
    propagates is scrubbed even when it never passed a logger-level filter."""
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, _NoTokensInLogs) for f in handler.filters):
            handler.addFilter(_NoTokensInLogs())


def configure_logging() -> None:
    level = os.environ.get("AETHER_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # Quiet the chatty third-party loggers
    for name in ("httpx", "httpcore", "asyncio", "matplotlib"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # Provider SDK records can contain credentials, inbound content and URLs.
    # Keep their diagnostics outside the log pipeline even at application DEBUG.
    for name in ("telegram", "telegram.Bot", "discord", "discord.http"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    _redact_tokens_from_access_log()
    _redact_content_from_handlers()
