"""The tool namespace: registration, visibility, indexing and dispatch.

Registration is where duplicates die. A tool is identified by ``id``
(``email.send``) and by its ``(capability, intent)`` pair; both must be
unique, and the error names the tool that already owns the slot. Visibility
is derived per turn from capability grants and backend health, never stored
per tool. The prompt gets a one-line index; full schemas are loaded on
demand and capped.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

import yaml

from ..config import ToolsConfig
from ..llm.types import WireSpec
from ..message_catalog import render
from ..origin import OriginKind, current_origin
from ..tools.grants import (
    ALL_GRANTED,
    ALL_HEALTHY,
    INTERNAL_CAPABILITIES,
    BackendHealth,
    CapabilityGrants,
)
from ..tools.model import MAX_SUMMARY, FieldError, PreparedCall, ToolBehavior, ToolSpec, claim_key
from ..tools.result import ToolOutcome
from .base import UnknownToolError
from .mail_allowlist import MailAllowlist
from .mcp_host import MCPHost

log = logging.getLogger("aether.connectors.registry")

NativeHandler = Callable[[dict[str, Any]], Awaitable[Any]]
Review = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
Preparation = Callable[[PreparedCall], Awaitable[None]]
Kind = Literal["native", "mcp", "provider"]

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "to",
        "of",
        "in",
        "on",
        "for",
        "and",
        "or",
        "is",
        "are",
        "was",
        "were",
        "be",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "you",
        "your",
        "me",
        "my",
        "we",
        "our",
        "i",
        "they",
        "them",
        "from",
        "via",
        "with",
        "at",
        "by",
        "as",
        "do",
        "does",
        "did",
        "can",
        "could",
        "will",
        "would",
        "should",
        "may",
        "might",
        "have",
        "has",
        "not",
        "no",
        "if",
        "what",
        "which",
        "how",
        "all",
        "any",
        "some",
    }
)


# A provider app key becomes the user-facing capability. Gmail is the email
# capability; the backend stays hidden in `backends`.
def provider_capability(source: str) -> str:
    return "email" if source == "gmail" else source


_DISCOVERY = yaml.safe_load(
    (Path(__file__).parents[1] / "tools/discovery.yaml").read_text(encoding="utf-8")
)


def _tokens(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    words = "".join(
        c if c.isalnum() or unicodedata.category(c).startswith("M") else " " for c in text
    )
    return {t for t in words.split() if (len(t) > 1 or not t.isascii()) and t not in _STOPWORDS}


def _summarise(description: str, fallback: str) -> str:
    """One line, at most the spec limit, without inventing a sentence."""
    text = " ".join((description or "").split())
    if not text:
        return fallback[:MAX_SUMMARY]
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0].strip()
    return (first or text)[:MAX_SUMMARY].rstrip()


@dataclass
class RegisteredTool:
    spec: ToolSpec
    kind: Kind
    handler: NativeHandler | None = None
    prepare: Preparation | None = None
    hints: dict[str, str] | None = None
    review: Review | None = None
    probe: Callable[[], Awaitable[bool]] | None = None
    connected: bool = True

    async def refresh_connection(self) -> bool:
        if self.probe is not None:
            try:
                self.connected = await self.probe()
            except Exception:
                log.warning("Connection check failed for %s", self.spec.id)
                self.connected = False
        return self.connected

    @property
    def effect(self):
        return self.spec.effect if self.kind != "native" else None

    @property
    def auth_mode(self):
        return self.spec.auth_mode

    @property
    def wire(self) -> WireSpec:
        return self.spec.wire()


@dataclass(frozen=True)
class LoadRefusal:
    name: str
    reason: Literal["unavailable", "limit"]


@dataclass(frozen=True)
class LoadResult:
    accepted: list[str]
    present: list[str]
    refused: list[LoadRefusal]
    remaining: int


class ToolRegistry:
    """Everything the model can call, one identity per intent."""

    def __init__(
        self,
        *,
        grants: CapabilityGrants | None = None,
        health: BackendHealth | None = None,
        max_loaded: int = ToolsConfig().max_loaded,
    ) -> None:
        from ..agent.outcomes import TERMINAL_TOOLS

        self._claims = dict.fromkeys(
            map(claim_key, (*TERMINAL_TOOLS, "compose_answer", "decide_message")), "reserved"
        )
        self._tools: dict[str, RegisteredTool] = {}
        self._aliases: dict[str, str] = {}
        self._intents: dict[tuple[str, str], str] = {}
        self._mcp_host: MCPHost | None = None
        self._mail_filter: MailAllowlist | None = None
        self.grants = grants or ALL_GRANTED
        self.health = health or ALL_HEALTHY
        self.max_loaded = max_loaded

    # -- registration ----------------------------------------------------------

    def _claim(self, spec: ToolSpec) -> None:
        owner = self._intents.get((spec.capability, spec.intent))
        if owner is not None:
            raise ValueError(f"{spec.capability}.{spec.intent} is already served by {owner!r}")
        for name in spec.claim_keys:
            owner = self._claims.get(name)
            if owner is not None:
                raise ValueError(f"tool name {name!r} is already registered by {owner!r}")

    def add_native(
        self,
        spec: ToolSpec | WireSpec,
        handler: NativeHandler,
        *,
        prepare: Preparation | None = None,
        hints: dict[str, str] | None = None,
    ) -> None:
        """Register one native tool.

        A ``ToolSpec`` carries the full identity; a bare ``WireSpec`` is
        accepted for small callers and tests, deriving ``capability.intent``
        from the wire name. The production path always passes a ToolSpec.
        """
        if isinstance(spec, WireSpec):
            spec = self._from_wire(spec)
        if not spec.revision:
            spec = replace(spec, revision=getattr(handler, "__qualname__", ""))
        self._claim(spec)
        self._tools[spec.id] = RegisteredTool(spec, "native", handler, prepare, hints)
        self._intents[(spec.capability, spec.intent)] = spec.id
        self._index_aliases(spec)

    def add_provider(
        self,
        spec: WireSpec,
        handler: NativeHandler,
        *,
        effect: Literal["read", "write", "destructive"],
        source: str,
        auth_mode: Literal["oauth", "token"],
        intent: str | None = None,
        required_scopes: tuple[str, ...] = (),
        account: str = "",
        revision: str = "",
        prepare: Preparation | None = None,
        review: Review | None = None,
        behavior: ToolBehavior | None = None,
    ) -> None:
        """Register one direct-provider action.

        The wire name is ``app__action``; the model-facing id is
        ``app.action``. The provider's declared effect maps to the risk
        vocabulary; the policy still checks the effect itself.
        """
        if effect not in ("read", "write", "destructive") or (
            behavior and (effect == "read") == behavior.protected
        ):
            raise ValueError("Invalid provider operation")
        legacy = spec.name
        action = intent or legacy.split("__", 1)[-1]
        capability = provider_capability(source)
        risk: Literal["read", "write", "external"] = (
            "read" if effect == "read" else "write" if effect == "write" else "external"
        )
        rich = ToolSpec(
            id=f"{capability}.{action}",
            capability=capability,
            intent=action,
            summary=_summarise(spec.description, f"{source} {action}"),
            description=spec.description or f"{source} {action}",
            risk=risk,
            raw_schema=spec.input_schema,
            backends=(source,),
            aliases=(legacy,),
            effect=effect,
            behavior=behavior,
            auth_mode=auth_mode,
            required_scopes=required_scopes,
            account=account,
            revision=revision or getattr(handler, "__qualname__", ""),
            decision="allow" if effect == "read" else "approval",
        )
        self._claim(rich)
        self._tools[rich.id] = RegisteredTool(rich, "provider", handler, prepare, review=review)
        self._intents[(rich.capability, rich.intent)] = rich.id
        self._index_aliases(rich)

    def pinned_read(self, tool: RegisteredTool) -> bool:
        check = getattr(self._mcp_host, "pinned_read", None)
        return bool(
            tool.kind == "mcp"
            and current_origin().kind == OriginKind.OWNER_MESSAGE
            and check
            and check(tool.spec.aliases[0], tool.spec.revision) is True
        )

    def attach_mcp(self, host: MCPHost) -> None:
        self._mcp_host = host

    def attach_mail_filter(self, mail_filter: MailAllowlist) -> None:
        self._mail_filter = mail_filter

    def sync_mcp_tools(self) -> int:
        """Pull the host's current tool list into the namespace.

        A server's tool is ``server.tool``; its capability is the server name
        and its backend is the server, so health can hide it when the
        watchdog says the server is down.
        """
        if self._mcp_host is None:
            return 0
        host = self._mcp_host
        offline = {
            c.name
            for c in getattr(host, "connections", ())
            if not c.ready or not getattr(c, "listed", True)
        }
        revision_for = getattr(host, "revision", None)
        pending: list[ToolSpec] = []
        for wire in host.tool_specs():
            server, sep, original = wire.name.partition("__")
            if not sep or server in offline or (revision_for and server != wire.source):
                continue
            revision = revision_for(wire.name) if revision_for else ""
            if revision is None:
                continue
            action = original.lower()
            if not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", action):
                action = "action_" + uuid5(NAMESPACE_URL, wire.name).hex
            pending.append(
                ToolSpec(
                    id=f"{server}.{action}",
                    capability=server,
                    intent=action,
                    summary=f"{server} {action}"[:MAX_SUMMARY],
                    description=wire.description,
                    risk="external",
                    effect="external",
                    decision="approval",
                    revision=revision,
                    remote_name=original,
                    raw_schema=wire.input_schema,
                    backends=(server,),
                    aliases=(wire.name,),
                )
            )

        counts = Counter(key for spec in pending for key in spec.claim_keys)
        unique = {}
        for spec in pending:
            if any(counts[key] > 1 for key in spec.claim_keys):
                log.warning("MCP name conflict for %s needs review", spec.aliases[0])
                continue
            unique[spec.id] = spec

        previous = {t.spec.id: t.spec for t in self._tools.values() if t.kind == "mcp"}
        changed = {
            spec.capability
            for name, spec in previous.items()
            if spec.capability not in offline
            and (name not in unique or unique[name].definition_digest != spec.definition_digest)
        }
        for server in changed:
            self.drop_server(server)

        added = 0
        for spec in unique.values():
            if spec.id in previous and spec.capability not in changed:
                continue
            try:
                self._claim(spec)
            except ValueError as exc:
                log.warning("withholding MCP tool %s: %s", spec.id, exc)
                continue
            added += spec.id not in previous
            self._tools[spec.id] = RegisteredTool(spec, "mcp")
            self._intents[(spec.capability, spec.intent)] = spec.id
            self._index_aliases(spec)
        return added

    def _index_aliases(self, spec: ToolSpec) -> None:
        for alias in (spec.id, spec.wire_name, *spec.aliases):
            if alias:
                self._claims[claim_key(alias)] = spec.id
                self._aliases[alias] = spec.id

    @staticmethod
    def _from_wire(wire: WireSpec) -> ToolSpec:
        capability, sep, intent = wire.name.partition("__")
        if not sep:
            capability, intent = "native", wire.name
        return ToolSpec(
            id=f"{capability}.{intent}",
            capability=capability,
            intent=intent,
            summary=_summarise(wire.description, intent),
            description=wire.description or intent,
            risk="external",
            raw_schema=wire.input_schema,
            aliases=(wire.name,),
            core=True,
            # a bare WireSpec is a test or small-caller registration, never
            # the production path; it carries no declaration and follows the
            # legacy classifier, exactly as before manifests existed
        )

    # -- visibility ------------------------------------------------------------

    def check_connection(self, name: str, probe: Callable[[], Awaitable[bool]]) -> None:
        tool = self.resolve(name)
        if not tool:
            raise UnknownToolError(name)
        tool.probe = probe
        tool.connected = False

    async def refresh_connections(self) -> None:
        for tool in tuple(self._tools.values()):
            if tool.probe:
                await tool.refresh_connection()

    def _healthy(self, spec: ToolSpec) -> bool:
        return not spec.backends or all(self.health.healthy(backend) for backend in spec.backends)

    def available(self, id_or_alias: str) -> bool:
        tool = self.resolve(id_or_alias)
        if tool is None:
            return False
        spec = tool.spec
        if not tool.connected:
            return False
        if tool.kind == "mcp" and (
            self._mcp_host is None
            or (spec.revision and self._mcp_host.revision(spec.aliases[0]) != spec.revision)
        ):
            return False
        return self.grants.granted(
            spec.grant_capability or spec.capability, native=tool.kind == "native"
        ) and self._healthy(spec)

    def visible(self) -> list[ToolSpec]:
        """Granted and healthy tools, in registration order."""
        return [tool.spec for tool in self._tools.values() if self.available(tool.spec.id)]

    def index(self) -> str:
        """The prompt index: one line per visible tool, nothing else."""
        return "\n".join(spec.index_line() for spec in self.visible())

    def core_specs(self) -> list[WireSpec]:
        return [
            tool.spec.wire()
            for tool in self._tools.values()
            if tool.spec.core and self.available(tool.spec.id)
        ]

    def schemas(self, ids: set[str]) -> list[WireSpec]:
        """The loaded ids' schemas, in registration order.

        Order matters: a provider's tool list is stable, and a deterministic
        prompt keeps provider-side caching honest.
        """
        wanted: set[str] = set()
        for raw in ids:
            tool = self.resolve(str(raw))
            if tool is not None:
                wanted.add(tool.spec.id)
        return [
            tool.wire
            for tool in self._tools.values()
            if tool.spec.id in wanted and self.available(tool.spec.id)
        ]

    def offer(self, loaded: set[str], compact: bool) -> list[WireSpec]:
        specs = self.core_specs()
        if loaded:
            specs.extend(self.schemas(loaded))
        for wire in specs:
            spec = self.resolve(wire.name).spec
            props = wire.input_schema["properties"]
            if compact:
                props["_plain"] = {
                    "type": "string",
                    "description": "Plain activity sentence without secrets or identifiers.",
                }
            if spec.pageable and "result_cursor" not in props:
                props["result_cursor"] = {
                    "type": "string",
                    "description": "For a truncated page, repeat the same read with its cursor.",
                }
            if spec.behavior.mode == "reuse" and spec.pageable and "result_refresh" not in props:
                props["result_refresh"] = {
                    "type": "boolean",
                    "description": "Request a fresh observation.",
                }
            if spec.core:
                continue
            # Sample recipients, dates or durations are not consent to use them.
            if spec.behavior.protected:
                wire.description += " Ask for missing required details before calling. Never guess."
                continue
            example = _DISCOVERY.get(spec.id, {}).get("example")
            if example is not None:
                spec.prepare(example)
                wire.description += " Example: " + json.dumps(
                    example, ensure_ascii=False, separators=(",", ":")
                )
        return specs

    def load_result(self, ids: list[str], loaded: set[str]) -> LoadResult:
        """Classify each request without spending slots on core tools or aliases."""
        accepted: list[str] = []
        present: list[str] = []
        refused: list[LoadRefusal] = []
        remaining = max(0, self.max_loaded - len(loaded))
        for raw in ids:
            tool = self.resolve(raw)
            if tool is None or not self.available(tool.spec.id):
                refused.append(LoadRefusal(raw, "unavailable"))
            elif tool.spec.core or tool.spec.id in loaded or tool.spec.id in accepted:
                present.append(tool.spec.id)
            elif not remaining:
                refused.append(LoadRefusal(tool.spec.id, "limit"))
            else:
                accepted.append(tool.spec.id)
                remaining -= 1
        return LoadResult(accepted, present, refused, remaining)

    def render_load(self, result: LoadResult, locale: str = "en") -> str:
        lines = []
        capped = [item.name for item in result.refused if item.reason == "limit"]
        for key, ids in (
            ("tools.loaded", result.accepted),
            ("tools.present", result.present),
            ("tools.limit", capped),
        ):
            if ids:
                names = ", ".join(self._display_name(i) for i in ids)
                lines.append(render(key, locale=locale, names=names))
        if any(item.reason == "unavailable" for item in result.refused):
            lines.append(render("tools.unavailable", locale=locale))
        lines.append(render("tools.remaining", locale=locale, count=result.remaining))
        return "\n".join(lines)

    def load(self, ids: list[str], loaded: set[str]) -> tuple[list[str], str]:
        result = self.load_result(ids, loaded)
        return result.accepted, self.render_load(result)

    def _display_name(self, tool_id: str) -> str:
        tool = self.resolve(tool_id)
        return tool.spec.wire_name if tool is not None else tool_id

    # -- use ------------------------------------------------------------------

    def resolve(self, id_or_alias: str) -> RegisteredTool | None:
        tool = self._tools.get(id_or_alias)
        if tool is not None:
            return tool
        target = self._aliases.get(id_or_alias)
        return self._tools.get(target) if target else None

    def aliases_for(self, id_or_alias: str) -> tuple[str, ...]:
        """Other registered names in stable order, without duplicates."""
        tool = self.resolve(id_or_alias)
        if tool is None:
            return ()
        names = dict.fromkeys((tool.spec.id, tool.spec.wire_name, *tool.spec.aliases))
        return tuple(name for name in names if name and name != id_or_alias)

    def is_internal(self, id_or_alias: str) -> bool:
        """True for Aether's own tools — not a provider app, not an MCP
        server that happens to share a capability's name."""
        tool = self.resolve(id_or_alias)
        return bool(
            tool is not None
            and tool.kind == "native"
            and tool.spec.capability in INTERNAL_CAPABILITIES
            and tool.spec.capability != "web"
        )

    def _drop_aliases(self, spec: ToolSpec) -> None:
        for alias in (spec.id, spec.wire_name, *spec.aliases):
            if alias and self._aliases.get(alias) == spec.id:
                self._claims.pop(claim_key(alias), None)
                del self._aliases[alias]

    def specs(self) -> list[WireSpec]:
        return [tool.wire for tool in self._tools.values()]

    def defs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self._tools.values()]

    def search(self, query: str, limit: int = ToolsConfig().search_results) -> list[ToolSpec]:
        """Keyword search over id, intent and summary, visible tools only."""
        words = _tokens(query)
        if not words:
            return []
        scored: list[tuple[int, ToolSpec]] = []
        for spec in self.visible():
            terms = _DISCOVERY.get(spec.id, {}).get("terms", "")
            haystack = f"{spec.id} {spec.intent} {spec.summary} {terms}"
            hits = len(words & _tokens(haystack))
            if hits:
                scored.append((hits, spec))
        scored.sort(key=lambda pair: (claim_key(query.strip()) not in pair[1].claim_keys, -pair[0]))
        return [spec for _, spec in scored[:limit]]

    def get(self, name: str) -> RegisteredTool | None:
        return self.resolve(name)

    def has_mcp_server(self, server: str) -> bool:
        """True when this MCP server contributed any tool to the namespace."""
        return any(
            tool.kind == "mcp" and tool.spec.capability == server for tool in self._tools.values()
        )

    def has_server(self, server: str) -> bool:
        """Only capability names exposed by the current index may appear in hints."""
        return any(spec.capability == server for spec in self.visible())

    def connected_apps(self) -> list[str]:
        return sorted(
            {
                spec.capability
                for spec in self.visible()
                if self._tools[spec.id].kind in ("provider", "mcp")
            }
        )

    def mcp_servers(self) -> list[str]:
        return sorted({tool.spec.capability for tool in self._tools.values() if tool.kind == "mcp"})

    def mcp_status(self) -> dict[str, bool]:
        if self._mcp_host is None:
            return {}
        return {conn.name: conn.ready for conn in self._mcp_host.connections}

    def server_action_count(self, server: str) -> int:
        return sum(
            1
            for tool in self._tools.values()
            if tool.kind == "mcp" and tool.spec.capability == server
        )

    def drop_server(self, server: str) -> int:
        ids = [
            tool_id
            for tool_id, tool in self._tools.items()
            if tool.kind == "mcp" and tool.spec.capability == server
        ]
        for tool_id in ids:
            tool = self._tools.pop(tool_id)
            self._intents.pop((tool.spec.capability, tool.spec.intent), None)
            self._drop_aliases(tool.spec)
        if ids:
            log.info("dropped %d tool(s) from mcp server %r", len(ids), server)
        return len(ids)

    def drop_app(self, app: str) -> int:
        ids = [
            tool_id
            for tool_id, tool in self._tools.items()
            if tool.kind == "provider" and app in tool.spec.backends
        ]
        for tool_id in ids:
            tool = self._tools.pop(tool_id)
            self._intents.pop((tool.spec.capability, tool.spec.intent), None)
            self._drop_aliases(tool.spec)
        if ids:
            log.info("dropped %d provider tool(s) from %r", len(ids), app)
        return len(ids)

    def drop_provider_tools(self) -> int:
        ids = [tool_id for tool_id, tool in self._tools.items() if tool.kind == "provider"]
        for tool_id in ids:
            tool = self._tools.pop(tool_id)
            self._intents.pop((tool.spec.capability, tool.spec.intent), None)
            self._drop_aliases(tool.spec)
        return len(ids)

    def native_names(self) -> list[str]:
        """Every registered native tool's wire name, in stable order."""
        return sorted(tool.spec.wire_name for tool in self._tools.values() if tool.kind == "native")

    def provider_apps(self) -> list[str]:
        return sorted(
            {
                backend
                for tool in self._tools.values()
                if tool.kind == "provider"
                for backend in tool.spec.backends
            }
        )

    def provider_action_count(self, app: str) -> int:
        return sum(
            1
            for tool in self._tools.values()
            if tool.kind == "provider" and app in tool.spec.backends
        )

    def __len__(self) -> int:
        return len(self._tools)

    # -- use ------------------------------------------------------------------

    async def prepare(
        self, tool: RegisteredTool, params: dict[str, Any], *, reviewing=False
    ) -> PreparedCall:
        try:
            ready = tool.spec.prepare(params)
            if tool.prepare:
                if reviewing and tool.spec.id == "whatsapp.send":
                    await tool.prepare(ready, reviewing=True)
                else:
                    await tool.prepare(ready)
        except FieldError as exc:
            if tool.hints and exc.field in tool.hints:
                raise FieldError(exc.field, tool.hints[exc.field]) from exc
            raise
        return ready

    async def execute(self, name: str, params: dict[str, Any]) -> str:
        """Legacy text view. Decisions use execute_outcome."""
        outcome = await self.execute_outcome(name, params)
        return outcome.data.get("server_reply", outcome.message)

    async def execute_outcome(
        self,
        name: str,
        params: dict[str, Any],
        *,
        destination=None,
        valid=None,
        operation=None,
        dispatch=None,
    ) -> ToolOutcome:
        """The same call, typed: status plus the plain sentence."""
        tool = self.resolve(name)
        if tool is None:
            raise UnknownToolError(f"unknown tool: {name}")
        # hiding is not the security boundary — authz is. But a tool that is
        # ungranted or whose backend is down must fail the same way whether
        # the model reached it through the prompt or a stale approval.
        if not await tool.refresh_connection() or not self.available(tool.spec.id):
            raise UnknownToolError(f"tool not available: {name}")
        try:
            if tool.spec.id == "whatsapp.send" and tool.kind == "native":
                if not destination or not valid or not valid() or not operation or not dispatch:
                    return ToolOutcome.refused(
                        "Request authorization for this WhatsApp message first."
                    )
                return await tool.handler(
                    tool.spec.prepare(params).arguments,
                    target=destination,
                    valid=valid,
                    op=operation,
                    dispatch=dispatch,
                )
            params = (await self.prepare(tool, params)).arguments
        except FieldError as exc:
            return ToolOutcome.refused(str(exc), field=exc.field)
        if self.resolve(name) is not tool or not self.available(name):
            raise UnknownToolError(name)
        wire_name = tool.spec.wire_name
        if tool.kind in ("native", "provider"):
            assert tool.handler is not None
            raw = await tool.handler(params)
            outcome = ToolOutcome.coerce(raw)
            if (
                tool.kind == "provider"
                and tool.spec.behavior.protected
                and outcome.status in ("ok", "empty")
                and not outcome.receipt
            ):
                outcome = ToolOutcome("uncertain", outcome.message)
        else:
            pinned = self.pinned_read(tool)
            if not pinned and current_origin().kind != OriginKind.APPROVED_CALL:
                raise UnknownToolError("This server action needs approval.")
            if self._mcp_host is None:
                raise UnknownToolError(f"mcp tool {name} has no host to route through")
            outcome = await self._mcp_host.call_outcome(tool.spec.aliases[0], params)

        if self._mail_filter is not None and tool.kind in ("provider", "mcp"):
            source = outcome.data if "messages" in outcome.data else outcome.message
            filtered = await self._mail_filter.filter_result(wire_name, source)
            if filtered != source:
                payload = json.loads(filtered) if isinstance(filtered, str) else filtered
                data = payload.get("data", payload)
                message = (
                    filtered
                    if isinstance(filtered, str)
                    else json.dumps({"data": data}, ensure_ascii=False)
                )
                # A content projection from before redaction is no longer evidence.
                outcome = replace(outcome, message=message, data=data, observations=())
                if outcome.status == "ok" and not outcome.cursor and data.get("messages") == []:
                    outcome = ToolOutcome.empty(message)
        if tool.kind == "mcp" and not pinned:
            return replace(
                ToolOutcome.uncertain(),
                data={"server_reply": outcome.message, "reported_error": outcome.is_error},
            )
        return outcome
