"""Model replies to authenticated Telegram and Discord DMs.

A direct message from a configured owner is answered with the model Aether
is set up to think with. Both halves of that decision are read inside the
reply's own lease and held nowhere: the live llm settings through the scoped
config, and the provider's key through the sealed credential store. Which
provider answers is the same routing the chat wire uses — the one the model
value names — so no copy of the choice, and no setup record, has to exist
first.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from ..config import LLMConfig, Settings
from ..llm.base import ProviderError
from ..llm.registry import provider_for, settings_with_resolved_keys
from ..llm.types import Message
from ..outbound import clean_outbound
from ..secret_store import SecretStore
from .egress import bot_chat_adapter
from .errors import VaultProtocolError
from .runtime import STORAGE_ERRORS
from .scope import VaultError

_SYSTEM = "You are Aether, a helpful personal assistant. Reply in plain language."
_TIMEOUT = 45
_SEND_TIMEOUT = 10
_GRANT_WAIT = 45
_LEASE_TTL = 120

log = logging.getLogger("aether.vault.chat")

BotReply = Callable[[str, Callable[[str], Awaitable[None]]], Awaitable[None]]


async def _reply(settings: Settings, llm: LLMConfig, messages: list[Message]) -> str:
    async with asyncio.timeout(_TIMEOUT):
        adapter = provider_for(settings, llm)
        with bot_chat_adapter(adapter):
            answer = await adapter.complete(_SYSTEM, messages, [])
    return clean_outbound(answer.text)


async def reply_to_bot_dm(
    serving, config_path: str | None, text: str, send: Callable[[str], Awaitable[None]]
) -> None:
    from .keyed_work import TransactionPool, _StoredSecrets, active_refs, scoped_config

    if not text.strip():
        return
    try:
        service = serving()
        refs = active_refs(service, ("credentials", "operations"))
        ver = refs["credentials"]
        async with service.work(
            operation="approved_dispatch",
            use_case="chat.reply",
            refs=refs.items(),
            ttl=_LEASE_TTL,
            grant_wait=_GRANT_WAIT,
            wake_notice=True,
        ) as work:
            async with work.transaction() as conn:
                tx = TransactionPool(conn)
                store = SecretStore.scoped(tx, work.scope, ver=ver)
                config = await scoped_config(tx, work.scope, refs["operations"], config_path)
                if not config.llm.model:
                    log.info("Bot reply skipped: no model is configured.")
                    return
                settings = await settings_with_resolved_keys(
                    Settings.without_env_file(), _StoredSecrets(store)
                )
            try:
                answer = await work.step(lambda: _reply(settings, config.llm, [Message.user(text)]))
            except ProviderError as exc:
                log.warning("Bot reply model call failed (%s).", type(exc).__name__)
                return
            except TimeoutError:
                log.warning("Bot reply timed out waiting for the model.")
                return
            if not answer:
                log.info("Bot reply skipped: model returned an empty reply.")
                return
            work.scope.require("credentials", ver)
            try:
                async with asyncio.timeout(_SEND_TIMEOUT):
                    await work.dispatch(lambda: send(answer))
            except TimeoutError:
                log.warning("Bot reply timed out sending the response.")
                return
    except* (VaultProtocolError, VaultError, *STORAGE_ERRORS):
        log.info("Bot reply is waiting for the phone vault.")
