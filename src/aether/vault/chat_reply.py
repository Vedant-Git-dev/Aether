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
import json
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace

from ..agent.traces import TURN, Traces, model_step, ordered_steps
from ..config import Settings
from ..llm.agent import run_tool_loop
from ..llm.base import ProviderError
from ..llm.registry import provider_for, settings_with_resolved_keys
from ..llm.types import Message, ToolCall, ToolResult, Turn
from ..origin import owner_message, use_origin
from ..outbound import clean_outbound
from ..secret_store import SecretStore
from ..workspace.store import WORKSPACE_TOOL_GUIDANCE, Workspace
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


_REMEMBER = "workspace__remember"
_LOOKUP = frozenset({"workspace__read", "workspace__search"})
_SAVE = re.compile(
    r"(?:please\s+)?(?:remember(?:\s+that)?\s+|"
    r"save\s+(?:this(?:\s+as\s+(?:a\s+)?(?:preference|fact))?\s*[:,—-]\s*|"
    r"(?:as\s+(?:a\s+)?(?:preference|fact)\s+)?that\s+)|"
    r"from now on[, :]\s*|going forward[, :]\s*)",
    re.IGNORECASE,
)
_CLAUSE = re.compile(r"([;.]\s+|\n+\s*|,?\s+and\s+(?:also\s+)?|,?\s+then\s+)", re.I)
_TRANSIENT = re.compile(
    r"\b(?:just this once|only this time|for this (?:reply|message) only)\b", re.I
)
_NO_SAVE = re.compile(r"\b(?:don['’]t|do not|never)\s+(?:save|remember)\b", re.I)
_ACKS = {
    "ok": "Saved to your workspace.",
    "profile_pending": "Added to your profile for confirmation.",
    "pending": "This change is waiting for your approval.",
    "refused": "The workspace refused this change.",
    "unavailable": "The workspace is unavailable for this chat.",
    "error": "I couldn’t confirm that this change was saved.",
    "missing": "I didn’t save this change to your workspace.",
}


def _normalized_text(text: str) -> str:
    return " ".join(text.casefold().strip().removesuffix(".").split())


@dataclass
class _SaveRequest:
    text: str
    kind: str | None
    correction: bool = False
    result: ToolResult | None = None

    def matches(self, call: ToolCall) -> bool:
        if self.kind is not None and call.arguments.get("kind") != self.kind:
            return False
        return _normalized_text(str(call.arguments.get("text", ""))) == _normalized_text(self.text)

    def acknowledgment(self) -> str:
        if self.result is None:
            return _ACKS["missing"]
        status = self.result.status
        return _ACKS.get(status, _ACKS["error"])


def _save_requests(text: str) -> tuple[list[_SaveRequest], bool]:
    text, correction = re.subn(r"^(?:actually|correction)[,:]\s*", "", text.strip(), flags=re.I)
    if not _SAVE.match(text) or _TRANSIENT.search(text) or _NO_SAVE.search(text):
        return [], False
    requests = []
    compound = False
    parts = ["", *_CLAUSE.split(text)]
    for separator, clause in zip(parts[::2], parts[1::2], strict=True):
        match = _SAVE.match(clause)
        if match:
            payload = clause[match.end() :].strip()
            if payload and payload not in {"this", "that"}:
                label = match.group().casefold()
                kind = None
                if any(word in label for word in ("preference", "from now on", "going forward")):
                    kind = "preference"
                elif "fact" in label:
                    kind = "fact"
                requests.append(_SaveRequest(payload, kind, bool(correction and not requests)))
        elif requests:
            if re.match(
                r"(?:show|give|tell|explain|write|format|list|answer|what|how|when|why|who|can you)\b",
                clause,
                re.I,
            ):
                compound = True
            elif not compound:
                requests[-1].text += separator + clause
    return requests, compound


async def _reply(
    settings, llm, text, tools, execute, record, context, requests, compound, needs_lookup
) -> Turn:
    system = _SYSTEM
    if tools:
        system += "\n" + WORKSPACE_TOOL_GUIDANCE
        if context:
            system += "\n\n" + context
    repair_used = False

    def repair():
        nonlocal repair_used
        if repair_used or not tools or not any(r.result is None for r in requests):
            return None
        repair_used = True
        return Message.user("Try the requested workspace change now using the offered tool.")

    def offered(active, history):
        pending = [r for r in requests if r.result is None]
        if pending and sum(bool(message.tool_calls) for message in history) == 2:
            follow_up = repair()
            if follow_up is not None:
                history.append(follow_up)
        if needs_lookup():
            return [tool for tool in tools if tool.name in _LOOKUP]
        return tools

    if requests and tools:
        system += (
            "\nFor this explicit save, pass the following text verbatim, one tool call per item:"
        )
        system += "\n" + json.dumps(
            [{"text": request.text, "kind": request.kind} for request in requests],
            ensure_ascii=False,
        )
        if any(request.correction for request in requests):
            system += (
                "\nThe owner is correcting an existing entry. Search for the topic using a short "
                "query first. On the write, put the current entry's ID in supersedes."
            )
        system += (
            "\nAether reports the outcome itself. Omit all save acknowledgments from your reply."
        )
        if compound:
            system += "\nAnswer the separate question in your reply."

    async with asyncio.timeout(_TIMEOUT):
        adapter = provider_for(settings, llm)
        with bot_chat_adapter(adapter, tools):
            turn, _ = await run_tool_loop(
                adapter,
                system,
                [Message.user(text)],
                offered,
                execute,
                max_iterations=3,
                on_turn=record,
                on_idle=repair,
                stop_after_tools=lambda: (
                    bool(requests) and not compound and all(r.result is not None for r in requests)
                ),
            )
            return turn


async def reply_to_bot_dm(
    serving,
    config_path: str | None,
    text: str,
    send: Callable[[str], Awaitable[None]],
    *,
    surface: str = "",
    lease_work=None,
    dispatch: Callable[[str], Awaitable[None]] | None = None,
    before_mutation=None,
) -> None:
    from .keyed_work import (
        ALERT_ACTION_TOOLS,
        LOCAL_ACTION_TOOLS,
        TransactionPool,
        _StoredSecrets,
        active_refs,
        local_action_agent,
        lock_workspace,
        optional_workspace_work,
        scaffold_workspace,
        scoped_config,
    )

    if not text.strip():
        return
    try:
        service = serving()
        refs = active_refs(service, ("credentials", "operations"))
        ver = refs["credentials"]
        operations = refs["operations"]
        manager = (
            nullcontext(lease_work)
            if lease_work is not None
            else optional_workspace_work(
                service,
                operation="approved_dispatch",
                use_case="chat.reply",
                refs=tuple(refs.items()),
                ttl=_LEASE_TTL,
                grant_wait=_GRANT_WAIT,
                writes={("operations", operations): 32},
                workspace_writes=16,
            )
        )
        async with manager as work:
            refs = dict(work.scope.refs)
            workspace_ver = None
            needs_scaffold = False
            context = ""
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
                workspace_available = "workspace" in refs and config.workspace.enabled
                if workspace_available or lease_work is not None:
                    _, registry = local_action_agent(
                        tx, work.scope, refs, config, alert_tools=lease_work is not None
                    )
                    offered_tools = LOCAL_ACTION_TOOLS if workspace_available else set()
                    if lease_work is not None:
                        offered_tools = offered_tools | ALERT_ACTION_TOOLS
                    schemas = registry.schemas(offered_tools)
                if workspace_available:
                    workspace_ver = refs["workspace"]
                    workspace = Workspace.scoped(tx, work.scope, ver=workspace_ver)
                    needs_scaffold = await workspace.scaffold_pending()
                    if not needs_scaffold:
                        context = await workspace.context_block()
            if needs_scaffold:
                if lease_work is None:
                    await work.step(lambda: scaffold_workspace(service))
                else:
                    async with work.transaction() as conn:
                        await lock_workspace(conn)
                        await Workspace.scoped(
                            TransactionPool(conn), work.scope, ver=workspace_ver
                        ).ensure_scaffold()
                async with work.transaction() as conn:
                    context = await Workspace.scoped(
                        TransactionPool(conn), work.scope, ver=workspace_ver
                    ).context_block()
            requests, compound = _save_requests(text)
            save_disallowed = bool(_TRANSIENT.search(text) or _NO_SAVE.search(text))
            offered_names = {schema.name for schema in schemas}
            lookup_done = False

            def needs_lookup():
                return not lookup_done and any(request.correction for request in requests)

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
                nonlocal lookup_done
                if call.name not in offered_names or (needs_lookup() and call.name not in _LOOKUP):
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
                async with lock:
                    request = None
                    if call.name == _REMEMBER and save_disallowed:
                        return ToolResult(
                            call.id,
                            call.name,
                            "The owner asked to keep this out of memory.",
                            True,
                            "refused",
                        )
                    if call.name == _REMEMBER and requests:
                        request = next((r for r in requests if r.matches(call)), None)
                        if request is None:
                            return ToolResult(
                                call.id, call.name, "Use the exact requested text.", True, "refused"
                            )
                        if request.result is not None:
                            return replace(request.result, tool_call_id=call.id)
                    records = list(trace["calls"])
                    try:
                        async with work.transaction() as conn:
                            if call.name not in _LOOKUP:
                                await lock_workspace(conn)
                            if request is not None and request.correction:
                                kind = call.arguments.get("kind")
                                workspace = Workspace.scoped(
                                    TransactionPool(conn), work.scope, ver=workspace_ver
                                )
                                file = "memory" if kind == "fact" else "user"
                                status = "confirmed" if kind == "profile" else "active"
                                current = {
                                    entry.id
                                    for entry in await workspace.entries(file)
                                    if entry.id and entry.status == status
                                }
                                supersedes = call.arguments.get("supersedes")
                                if kind not in {"preference", "profile", "fact"} or not (
                                    isinstance(supersedes, list)
                                    and supersedes
                                    and all(
                                        isinstance(item, str) and item in current
                                        for item in supersedes
                                    )
                                ):
                                    return ToolResult(
                                        call.id,
                                        call.name,
                                        "Find the current entry and include its ID in supersedes.",
                                        True,
                                        "refused",
                                    )
                            agent, _ = local_action_agent(
                                TransactionPool(conn),
                                work.scope,
                                refs,
                                config,
                                alert_tools=lease_work is not None,
                            )
                            mutate = before_mutation is not None and call.name not in _LOOKUP
                            if mutate and work.job.checkpoint == 1:
                                await before_mutation(conn)
                            with use_origin(owner_message()):
                                result = await agent._execute(call, trace=records)
                        if mutate and work.job.checkpoint == 1:
                            work.job.checkpoint = 2
                    except (Exception, asyncio.CancelledError):
                        trace["calls"].append(
                            {
                                "id": call.id,
                                "plain": "Could not confirm the workspace action",
                                "decision": "error",
                                "status": "error",
                                "is_error": True,
                            }
                        )
                        if request is not None:
                            request.result = ToolResult(
                                call.id, call.name, _ACKS["error"], True, "error"
                            )
                        raise
                    trace["calls"][:] = records
                    if call.name in _LOOKUP and result.status in {"ok", "empty"}:
                        lookup_done = True
                    if request is not None:
                        if (
                            result.status == "ok"
                            and call.arguments.get("kind") == "profile"
                            and call.arguments.get("source") != "user"
                        ):
                            request.result = replace(result, status="profile_pending")
                        else:
                            request.result = result
                    return result

            try:
                try:
                    turn = await work.step(
                        lambda: _reply(
                            settings,
                            config.llm,
                            text,
                            schemas,
                            execute,
                            record,
                            context,
                            requests,
                            compound,
                            needs_lookup,
                        )
                    )
                except ProviderError as exc:
                    log.warning("Bot reply model call failed (%s).", type(exc).__name__)
                    trace["error"] = "The model could not answer."
                    record(Turn())
                    if not requests:
                        return
                    turn = Turn()
                except TimeoutError:
                    log.warning("Bot reply timed out waiting for the model.")
                    trace["error"] = "The model took too long to answer."
                    record(Turn())
                    if not requests:
                        return
                    turn = Turn()
                answer = clean_outbound(turn.text)
                if requests:
                    saved = [
                        r.acknowledgment() if schemas else _ACKS["unavailable"] for r in requests
                    ]
                    if len(requests) > 1:
                        saved = [f"Change {i}. {status}" for i, status in enumerate(saved, 1)]
                    if not compound or any(
                        r.result is None or r.result.status != "ok" for r in requests
                    ):
                        answer = ""
                    answer = "\n\n".join(filter(None, [answer, *saved]))
                if not answer:
                    log.info("Bot reply skipped: model returned an empty reply.")
                    trace["error"] = "The model returned an empty answer."
                    return
                work.scope.require("credentials", ver)
                try:
                    async with asyncio.timeout(_SEND_TIMEOUT):
                        if dispatch is None:
                            await work.dispatch(lambda: send(answer))
                        else:
                            await dispatch(answer)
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
        if lease_work is not None:
            raise
        log.info("Bot reply is waiting for vault access.")
