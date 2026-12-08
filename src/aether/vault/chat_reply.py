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

from ..agent.traces import TURN, Traces, model_step, ordered_steps
from ..config import LLMConfig, Settings
from ..llm.agent import run_tool_loop
from ..llm.base import ProviderError
from ..llm.registry import provider_for, settings_with_resolved_keys
from ..llm.types import Message, ToolCall, ToolResult, Turn
from ..origin import owner_message, use_origin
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


async def _reply(settings: Settings, llm: LLMConfig, text: str, tools, execute, record) -> Turn:
    async with asyncio.timeout(_TIMEOUT):
        adapter = provider_for(settings, llm)
        with bot_chat_adapter(adapter, tools):
            turn, _ = await run_tool_loop(
                adapter,
                _SYSTEM,
                [Message.user(text)],
                tools,
                execute,
                max_iterations=3,
                on_turn=record,
            )
            return turn


async def reply_to_bot_dm(
    serving,
    config_path: str | None,
    text: str,
    send: Callable[[str], Awaitable[None]],
    *,
    surface: str = "",
) -> None:
    from .keyed_work import (
        LOCAL_ACTION_TOOLS,
        TransactionPool,
        _StoredSecrets,
        active_refs,
        local_action_agent,
        optional_workspace_work,
        scoped_config,
    )

    if not text.strip():
        return
    try:
        service = serving()
        refs = active_refs(service, ("credentials", "operations"))
        ver = refs["credentials"]
        operations = refs["operations"]
        async with optional_workspace_work(
            service,
            operation="approved_dispatch",
            use_case="chat.reply",
            refs=tuple(refs.items()),
            ttl=_LEASE_TTL,
            grant_wait=_GRANT_WAIT,
            wake_notice=True,
            writes={("operations", operations): 32},
            workspace_writes=16,
        ) as work:
            refs = dict(work.scope.refs)
            async with work.transaction() as conn:
                tx = TransactionPool(conn)
                store = SecretStore.scoped(tx, work.scope, ver=ver)
                config = await scoped_config(tx, work.scope, operations, config_path)
                if not config.llm.model:
                    log.info("Bot reply skipped: no model is configured.")
                    return
                settings = await settings_with_resolved_keys(
                    Settings.without_env_file(), _StoredSecrets(store)
                )
                schemas = []
                if "workspace" in refs and config.workspace.enabled:
                    _, registry = local_action_agent(tx, work.scope, refs, config)
                    schemas = registry.schemas(set(LOCAL_ACTION_TOOLS))
            trace = {
                "trigger": {"messages": [{"surface": surface, "handle": "user", "text": text}]},
                "calls": [],
                "chat_output": [],
            }
            proposals = []
            lock = asyncio.Lock()

            def record(turn: Turn) -> None:
                proposals.append(
                    (model_step(turn), len(trace["calls"]), [call.id for call in turn.tool_calls])
                )

            async def execute(call: ToolCall) -> ToolResult:
                if call.name not in {schema.name for schema in schemas}:
                    result = ToolResult(
                        call.id, call.name, "That action was not offered.", True, "refused"
                    )
                    trace["calls"].append(
                        {
                            "id": call.id,
                            "plain": "Requested an unavailable action",
                            "decision": "deny",
                            "status": "refused",
                        }
                    )
                    return result
                async with lock, work.transaction() as conn:
                    agent, _ = local_action_agent(TransactionPool(conn), work.scope, refs, config)
                    with use_origin(owner_message()):
                        return await agent._execute(call, trace=trace["calls"])

            try:
                try:
                    turn = await work.step(
                        lambda: _reply(settings, config.llm, text, schemas, execute, record)
                    )
                except ProviderError as exc:
                    log.warning("Bot reply model call failed (%s).", type(exc).__name__)
                    trace["error"] = "The model could not answer."
                    record(Turn())
                    return
                except TimeoutError:
                    log.warning("Bot reply timed out waiting for the model.")
                    trace["error"] = "The model took too long to answer."
                    record(Turn())
                    return
                answer = clean_outbound(turn.text)
                if not answer:
                    log.info("Bot reply skipped: model returned an empty reply.")
                    trace["error"] = "The model returned an empty answer."
                    return
                work.scope.require("credentials", ver)
                try:
                    async with asyncio.timeout(_SEND_TIMEOUT):
                        await work.dispatch(lambda: send(answer))
                except TimeoutError:
                    log.warning("Bot reply timed out sending the response.")
                    trace["error"] = "Chat delivery could not be confirmed."
                    return
                except Exception:
                    trace["error"] = "Chat delivery could not be confirmed."
                    raise
                trace["chat_output"].append(answer)
            finally:
                trace["model_steps"] = ordered_steps(proposals, trace["calls"])
                try:
                    async with work.transaction() as conn:
                        await Traces.scoped(
                            TransactionPool(conn), work.scope, ver=operations
                        ).create(kind=TURN, label="Chat reply", payload=trace)
                except Exception as exc:
                    log.warning("Could not save the chat trace (%s).", type(exc).__name__)
    except* (VaultProtocolError, VaultError, *STORAGE_ERRORS):
        log.info("Bot reply is waiting for the phone vault.")
