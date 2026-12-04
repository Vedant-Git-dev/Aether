"""Phone-authorized model setup and replies to authenticated Telegram and Discord DMs."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
from google import genai
from openai import AsyncOpenAI
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from ..api.uploads import bounded_body
from ..config_validation import is_placeholder
from ..llm.anthropic_provider import AnthropicProvider
from ..llm.gemini_provider import GeminiProvider
from ..llm.model_list import fetch_models
from ..llm.openai_provider import OpenAIProvider
from ..llm.types import Message
from ..outbound import clean_outbound
from ..secret_store import CHAT_SETUP_RECORD, SecretStore
from .egress import bot_chat_adapter
from .errors import VaultProtocolError
from .runtime import STORAGE_ERRORS
from .schema import loads_strict
from .scope import VaultError

_PROVIDER_URLS = {
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "groq": "https://api.groq.com/openai/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "ollama": "http://127.0.0.1:11434/v1",
    "openai": "https://api.openai.com/v1",
}
_SYSTEM = "You are Aether, a helpful personal assistant. Reply in plain language."
_TIMEOUT = 20
_SETUP_PATH = "/api/setup/chat"
_MODELS_PATH = "/api/setup/models"
CHAT_ROUTES = {
    ("GET", _SETUP_PATH),
    ("POST", _SETUP_PATH),
    ("POST", _MODELS_PATH),
}


@asynccontextmanager
async def _client(provider: str, key: str):
    url = _PROVIDER_URLS[provider]
    if provider == "gemini":
        client = genai.Client(
            api_key=key,
            vertexai=False,
            http_options=genai.types.HttpOptions(
                base_url=url, async_client_args={"trust_env": False, "follow_redirects": False}
            ),
        )
        async with client.aio:
            yield client
        return
    cls, transport = (
        (AsyncAnthropic, DefaultAsyncHttpxClient)
        if provider == "anthropic"
        else (AsyncOpenAI, httpx.AsyncClient)
    )
    async with cls(
        base_url=url,
        api_key=key,
        max_retries=0,
        timeout=_TIMEOUT,
        http_client=transport(trust_env=False, follow_redirects=False, timeout=_TIMEOUT),
    ) as client:
        yield client


async def _models(provider: str, key: str) -> list[str]:
    async with asyncio.timeout(_TIMEOUT), _client(provider, key) as client:
        models = await fetch_models(provider, key, client=client)
    return sorted(set(models))


async def _reply(settings: dict, messages: list[Message]) -> str:
    provider, model, key = (settings[name] for name in ("provider", "model", "key"))
    async with asyncio.timeout(_TIMEOUT), _client(provider, key) as client:
        if provider == "anthropic":
            capabilities = await client.models.retrieve(model)
            output_limit = getattr(capabilities, "max_tokens", None)
            if not isinstance(output_limit, int) or output_limit <= 0:
                raise VaultProtocolError("unavailable")
            adapter = AnthropicProvider(client, model, max_tokens=output_limit, thinking=None)
        elif provider == "gemini":
            adapter = GeminiProvider(client, model, max_tokens=None)
        else:
            adapter = OpenAIProvider(client, model, max_tokens_param=None)
        with bot_chat_adapter(adapter):
            answer = await adapter.complete(_SYSTEM, messages, [])
    return clean_outbound(answer.text)


async def _body(request, fields: set[str]) -> dict:
    content_type = request.headers.get("content-type", "").partition(";")[0].lower()
    if content_type != "application/json":
        raise VaultProtocolError("bad_field")
    try:
        body = loads_strict(b"".join([chunk async for chunk in bounded_body(request, 128 * 1024)]))
    except HTTPException:
        raise VaultProtocolError("bad_field") from None
    if not isinstance(body, dict) or body.keys() != fields:
        raise VaultProtocolError("bad_field")
    return body


def _text(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise VaultProtocolError("bad_field")
    return value.strip()


def _provider(body: dict) -> tuple[str, str]:
    provider = _text(body["provider"])
    if provider not in _PROVIDER_URLS:
        raise VaultProtocolError("bad_field")
    if provider == "ollama" and body["key"] == "":
        return provider, "ollama"
    key = _text(body["key"])
    if provider == "ollama" or is_placeholder(key):
        raise VaultProtocolError("bad_field")
    return provider, key


log = logging.getLogger("aether.vault.chat")


async def serve_chat_setup(request, service, token, receive, send) -> None:
    from .keyed_work import TransactionPool, _require_delivery_session, active_refs

    channels = getattr(request.app.state, "bot_chat_channels", ())
    if request.method == "GET":
        async with service._fence() as conn:
            await _require_delivery_session(conn, token, service)
            ready = await SecretStore.chat_configured(conn)
            await JSONResponse({"ready": ready, "channels": channels})(request.scope, receive, send)
        return

    catalog = request.url.path == _MODELS_PATH
    fields = {"provider", "key"}
    if not catalog:
        fields |= {"channel", "model"}
    body = await _body(request, fields)
    provider, key = _provider(body)
    if not catalog and body["channel"] not in channels:
        raise VaultProtocolError("bad_field")
    async with service._fence() as conn:
        await _require_delivery_session(conn, token, service)
        try:
            models = await _models(provider, key)
        except Exception:
            raise VaultProtocolError("unavailable") from None
        if catalog:
            await JSONResponse({"models": models})(request.scope, receive, send)
            return

    channel, model = _text(body["channel"]), _text(body["model"])
    if channel not in channels or model not in models:
        raise VaultProtocolError("bad_field")
    refs = active_refs(service, ("credentials",))
    ver = refs["credentials"]
    async with (
        service.work(
            operation="credential_write",
            use_case="chat.setup",
            refs=refs.items(),
            writes={("credentials", ver): 1},
            ttl=30,
            grant_wait=12,
        ) as work,
        work.transaction() as conn,
    ):
        await _require_delivery_session(conn, token, service)
        store = SecretStore.scoped(TransactionPool(conn), work.scope, ver=ver)
        await store.lock_chat_settings()
        await store.clear_chat_ready()
        await store.set(
            CHAT_SETUP_RECORD,
            json.dumps(
                {
                    "channel": channel,
                    "provider": provider,
                    "model": model,
                    "key": key,
                    "enabled_at": int(datetime.now(UTC).timestamp()),
                }
            ),
        )
    async with service._fence() as conn:
        await _require_delivery_session(conn, token, service)
        await JSONResponse({"saved": True})(request.scope, receive, send)


BotReply = Callable[[str, str, datetime, Callable[[str], Awaitable[None]]], Awaitable[None]]


async def reply_to_bot_dm(
    serving, channel: str, text: str, sent_at: datetime, send: Callable[[str], Awaitable[None]]
) -> None:
    from .keyed_work import TransactionPool, active_refs

    if not text.strip():
        return
    try:
        service = serving()
        async with service._fence() as conn:
            if not await SecretStore.chat_saved(conn):
                return
        refs = active_refs(service, ("credentials",))
        ver = refs["credentials"]
        async with (
            service.work(
                operation="approved_dispatch",
                use_case="chat.reply",
                refs=refs.items(),
                writes={("credentials", ver): 1},
                ttl=45,
                grant_wait=12,
            ) as work,
            work.transaction() as conn,
        ):
            store = SecretStore.scoped(TransactionPool(conn), work.scope, ver=ver)
            await store.lock_chat_settings()
            saved = await store.get(CHAT_SETUP_RECORD)
            if saved is None:
                return
            settings = json.loads(saved)
            if settings["channel"] != channel or sent_at.timestamp() < settings["enabled_at"]:
                return
            try:
                answer = await _reply(settings, [Message.user(text)])
                if not answer:
                    return
                work.scope.require("credentials", ver)
                async with asyncio.timeout(10):
                    await send(answer)
            except Exception:
                log.warning("Bot reply could not be confirmed.")
                return
            if not await SecretStore.chat_configured(conn):
                await store.mark_chat_ready()
    except* (VaultProtocolError, VaultError, *STORAGE_ERRORS):
        log.info("Bot reply is waiting for the phone vault.")
