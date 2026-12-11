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
from datetime import UTC, datetime
from time import monotonic
from zoneinfo import ZoneInfo

from ..agent.traces import TURN, Traces, model_step, ordered_steps
from ..config import Settings
from ..llm.agent import run_tool_loop
from ..llm.base import ProviderError
from ..llm.failures import classify_provider_failure
from ..llm.registry import provider_for, settings_with_resolved_keys
from ..llm.types import Message, ToolCall, ToolResult, Turn
from ..logging_setup import BOT_MODEL_FAILURE
from ..message_catalog import render
from ..origin import owner_message, use_origin
from ..outbound import clean_outbound
from ..secret_store import SecretStore
from ..workspace.store import WORKSPACE_TOOL_GUIDANCE, Workspace
from .chat_plan import POLICY, REPLY_CHECK, BotTurn, ChatPlan, bounded_history, matches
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
    settings,
    llm,
    text,
    tools,
    execute,
    record,
    record_rejection,
    context,
    requests,
    compound,
    needs_lookup,
    envelope=None,
    timezone="UTC",
    locale="en",
    aliases=None,
    history=(),
) -> Turn:
    system = _SYSTEM
    if tools:
        if envelope is None or requests:
            system += "\n" + WORKSPACE_TOOL_GUIDANCE
        if context:
            if envelope is None or requests:
                system += "\n\n" + context
            else:
                system += "\n\nOwner preferences and notes for context only:\n" + context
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
            if envelope is not None and not requests:
                recent = bounded_history(history, text, llm.max_tokens)
                messages = [*recent, Message.user(text)]
                now = envelope.received_at.astimezone(ZoneInfo(timezone))
                facts = f"Message time: {now.isoformat()} ({timezone}). Origin: {envelope.surface}. Locale: {locale}."
                past_effects = [
                    receipt for row in history[-8:] for receipt in row.get("receipts", [])
                ]
                if past_effects:
                    facts += (
                        "\nPreviously recorded action references. Check current records before relying "
                        "on their status, and clarify if several match: " + json.dumps(past_effects)
                    )

                # The interpreter cannot execute a tool. Its output bounds what the executor can do.
                catalog = json.dumps(
                    [
                        {
                            "name": item.name,
                            "purpose": item.description,
                            "schema": item.input_schema,
                        }
                        for item in tools
                    ],
                    ensure_ascii=False,
                )
                instructions = f"{system}\n{POLICY}\n{facts}\nAvailable capabilities: {catalog}"

                async def interpret(prompt):
                    started = monotonic()
                    interpretation = await adapter.complete(prompt, messages, [])
                    record(interpretation, [], monotonic() - started)
                    return ChatPlan.parse(interpretation)

                plan = await interpret(instructions)
                if plan is None:
                    plan = await interpret(
                        instructions
                        + "\nThe previous response did not match the required JSON format. "
                        "Return a fresh interpretation of the original message using the examples."
                    )
                if plan is None:
                    record_rejection("The model did not return a usable plan.")
                    return Turn(text=render("chat.action_unconfirmed", locale=locale))
                if plan.mode in {"reply", "clarify"}:
                    started = monotonic()
                    draft = Message.user(json.dumps({"request": text, "draft": plan.text}))
                    verdict = await adapter.complete(REPLY_CHECK, [*recent, draft], [])
                    record(verdict, [], monotonic() - started)
                    if verdict.tool_calls or verdict.text.strip() != "PASS":
                        record_rejection(
                            "The reply could not be verified without an action receipt."
                        )
                        return Turn(text=render("chat.action_unconfirmed", locale=locale))
                    return Turn(text=plan.text)
                if plan.mode == "unavailable":
                    record_rejection("The model marked the request as unsupported.")
                    return Turn(text=render("chat.action_unconfirmed", locale=locale))
                for action in plan.actions:
                    action.name = (aliases or {}).get(action.name, action.name)
                plan_names = {action.name for action in plan.actions}
                selected = [item for item in tools if item.name in plan_names]
                if {item.name for item in selected} != plan_names:
                    record_rejection(
                        "The model selected a tool that was not available to this chat."
                    )
                    return Turn(text=render("chat.action_unconfirmed", locale=locale))
                if getattr(adapter, "supports_tools", True):
                    started = monotonic()
                    proposal = await adapter.complete(
                        f"{system}\n{facts}\nPropose the requested actions through the offered tools. "
                        "Use the exact arguments from this interpretation: "
                        + json.dumps([action.model_dump() for action in plan.actions]),
                        messages,
                        selected,
                    )
                    record(proposal, selected, monotonic() - started)
                    calls = proposal.tool_calls
                else:
                    calls = [
                        ToolCall(f"action-{i}", action.name, action.arguments)
                        for i, action in enumerate(plan.actions)
                    ]
                for call in calls:
                    call = replace(call, name=(aliases or {}).get(call.name, call.name))
                    action = next((item for item in plan.actions if matches(item, call)), None)
                    if action is not None and action._result is None:
                        try:
                            action._result = await execute(call, authorized=True)
                        except (VaultError, VaultProtocolError, *STORAGE_ERRORS):
                            raise
                        except Exception as exc:
                            log.warning(
                                "Could not verify the chat action (%s).", type(exc).__name__
                            )
                            action._result = ToolResult(
                                call.id,
                                call.name,
                                render("chat.action_unconfirmed", locale=locale),
                                True,
                                "error",
                            )
                    elif action is None:
                        record_rejection(
                            "The proposed action details differed from the interpreted request."
                            if call.name in plan_names
                            else "The model proposed a different tool from the interpreted request."
                        )
                        await execute(call, authorized=False)
                answers = []
                for action in plan.actions:
                    result = action._result
                    if result is None or (
                        result.status == "ok"
                        and not result.data.get("receipt")
                        and not result.data.get("read_only")
                    ):
                        answers.append(render("chat.action_unconfirmed", locale=locale))
                    elif result.status == "pending":
                        answers.append(render("chat.action_pending", locale=locale))
                    else:
                        answers.append(result.data.get("confirmation", result.content))
                return Turn(text="\n\n".join(answers))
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
    dispatch: Callable[[str, list[dict]], Awaitable[bool]] | None = None,
    turn_envelope: BotTurn | None = None,
    history=(),
    prepare_reminder=None,
    alert_visible=None,
    chat_recall=None,
    before_mutation=None,
) -> None:
    from .keyed_work import (
        TransactionPool,
        _StoredSecrets,
        active_refs,
        local_action_agent,
        lock_workspace,
        optional_workspace_work,
        scaffold_workspace,
        scoped_config,
    )

    started = monotonic()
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
                aliases = {}
                workspace_available = "workspace" in refs and config.workspace.enabled
                if workspace_available or lease_work is not None:
                    _, registry = local_action_agent(
                        tx,
                        work.scope,
                        refs,
                        config,
                        alert_tools=lease_work is not None,
                        chat_recall=chat_recall,
                    )
                    schemas = registry.local_schemas()
                    aliases = registry.local_aliases()
                if workspace_available:
                    workspace_ver = refs["workspace"]
                    workspace = Workspace.scoped(tx, work.scope, ver=workspace_ver)
                    needs_scaffold = await workspace.scaffold_pending()
                    if not needs_scaffold:
                        context = await workspace.context_block(
                            include_references=turn_envelope is not None
                        )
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
                    ).context_block(include_references=turn_envelope is not None)
            requests, compound = _save_requests(text) if turn_envelope is None else ([], False)
            save_disallowed = turn_envelope is None and bool(
                _TRANSIENT.search(text) or _NO_SAVE.search(text)
            )
            offered_names = {schema.name for schema in schemas}
            lookup_done = False

            def needs_lookup():
                return not lookup_done and any(request.correction for request in requests)

            trace = {
                "trigger": {"messages": [{"surface": surface, "handle": "user", "text": text}]},
                "calls": [],
                "chat_output": [],
                "timing": {"context_seconds": monotonic() - started},
                "provider_requests": [],
            }
            if turn_envelope is not None:
                trace["turn_ref"] = work.job.job.hex()
                trace["delivery"] = "unconfirmed"
                trace["timing"]["queue_seconds"] = max(
                    0, (datetime.now(UTC) - turn_envelope.admitted_at).total_seconds()
                )
            receipts = []
            proposals = []
            lock = asyncio.Lock()

            def record(turn: Turn, offered=None, elapsed=None) -> None:
                if offered is not None:
                    trace["provider_requests"].append(
                        {"offered": [item.name for item in offered], "seconds": elapsed}
                    )
                proposals.append(
                    (model_step(turn), len(trace["calls"]), [call.id for call in turn.tool_calls])
                )

            def record_rejection(reason: str) -> None:
                trace["error"] = reason

            async def execute(call: ToolCall, *, authorized=None) -> ToolResult:
                nonlocal lookup_done
                if authorized is False:
                    trace["calls"].append(
                        {
                            "id": call.id,
                            "plain": "Proposed a different action than requested",
                            "decision": "deny",
                            "status": "refused",
                        }
                    )
                    return ToolResult(
                        call.id, call.name, "That action was not requested.", True, "refused"
                    )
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
                    tool_started = monotonic()
                    try:
                        async with work.transaction() as conn:
                            if request is not None:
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

                            async def prepare(spec, after_seconds):
                                return await prepare_reminder(conn, spec, after_seconds)

                            agent, registry = local_action_agent(
                                TransactionPool(conn),
                                work.scope,
                                refs,
                                config,
                                alert_tools=lease_work is not None,
                                prepare_reminder=prepare if prepare_reminder is not None else None,
                                alert_visible=alert_visible,
                                chat_recall=(lambda query: chat_recall(conn, query))
                                if chat_recall
                                else None,
                            )
                            registered = registry.get(call.name)
                            if registered is None:
                                return ToolResult(
                                    call.id,
                                    call.name,
                                    "That action is unavailable.",
                                    True,
                                    "unavailable",
                                )
                            read_only = registered.spec.risk == "read" and registered.effect in {
                                None,
                                "read",
                            }
                            if (
                                turn_envelope is not None
                                and not read_only
                                and not authorized
                                and request is None
                            ):
                                return ToolResult(
                                    call.id,
                                    call.name,
                                    "That action was not requested.",
                                    True,
                                    "refused",
                                )
                            if authorized:
                                args = {
                                    key: value
                                    for key, value in call.arguments.items()
                                    if key != "_plain"
                                }
                                try:
                                    registry.validate_arguments(call.name, args)
                                except ValueError:
                                    return ToolResult(
                                        call.id,
                                        call.name,
                                        "Please clarify the details of that action.",
                                        True,
                                        "refused",
                                    )
                            if not read_only and request is None:
                                await lock_workspace(conn)
                            mutate = before_mutation is not None and not read_only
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
                    if records and len(records) > len(trace["calls"]):
                        records[-1]["seconds"] = monotonic() - tool_started
                        if result.data.get("receipt"):
                            records[-1]["effect_committed"] = True
                            receipt = result.data["receipt"]
                            receipts.append({"tool": call.name, **receipt})
                    trace["calls"][:] = records
                    if read_only:
                        result = replace(result, data={**result.data, "read_only": True})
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
                            record_rejection,
                            context,
                            requests,
                            compound,
                            needs_lookup,
                            turn_envelope,
                            config.memory.default_timezone,
                            config.agent.locale,
                            aliases,
                            history,
                        )
                    )
                except ProviderError as exc:
                    failure = classify_provider_failure(exc)
                    log.warning(BOT_MODEL_FAILURE, failure.kind, len(proposals))
                    trace["error"] = failure.cause
                    if not requests and turn_envelope is None:
                        return
                    turn = Turn(text=trace["error"])
                except TimeoutError:
                    log.warning("Bot reply timed out waiting for the model.")
                    trace["error"] = "The model took too long to answer."
                    if not requests and turn_envelope is None:
                        return
                    turn = Turn(text=trace["error"])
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
                    if turn_envelope is None:
                        return
                    answer = render("chat.action_unconfirmed", locale=config.agent.locale)
                work.scope.require("credentials", ver)
                send_started = monotonic()
                try:
                    async with asyncio.timeout(_SEND_TIMEOUT):
                        if dispatch is None:
                            await work.dispatch(lambda: send(answer))
                        else:
                            if not await dispatch(answer):
                                trace["error"] = "Chat delivery could not be confirmed."
                                return
                except TimeoutError:
                    log.warning("Bot reply timed out sending the response.")
                    trace["error"] = "Chat delivery could not be confirmed."
                    return
                except Exception:
                    trace["error"] = "Chat delivery could not be confirmed."
                    raise
                finally:
                    trace["timing"]["transport_seconds"] = monotonic() - send_started
                if turn_envelope is not None:
                    trace["delivery"] = "sent"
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
