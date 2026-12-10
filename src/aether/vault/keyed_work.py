"""Admission and request-local service construction for private reads."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from hmac import digest as hmac_digest
from pathlib import Path
from time import monotonic, time
from typing import Any
from uuid import UUID

import httpx
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..agent import AgentLoop, CaptureRequestBox, SurfaceFanout, register_native_tools
from ..agent.settings import AgentSettings
from ..agent.traces import SCHEDULED, ScheduledTraceFailure, Traces
from ..alerts.engine import AlertEngine
from ..alerts.notifications import AlertNotifications
from ..alerts.store import AlertStore
from ..api.uploads import bounded_body, read_upload
from ..authz.approvals import Approvals
from ..authz.audit import AuditLog, audit_page_versions
from ..authz.policy import Policy
from ..config import AppConfig, Settings, load_config
from ..config_store import ConfigManager, ConfigOverrides
from ..config_validation import is_missing
from ..connectors.mail_allowlist import MailAllowlist
from ..connectors.registry import ToolRegistry
from ..counters import DailyCounters
from ..credential_probe import probe_credential
from ..llm.base import ProviderError as ModelProviderError
from ..llm.embedding_models import EmbeddingRoute, embedding_model, embedding_route
from ..llm.model_list import ModelCatalog
from ..logging_setup import PANEL_TIMING
from ..media.store import MediaStore
from ..memory.commitments import Commitments
from ..memory.control import MemoryControl
from ..memory.crypto import CryptoError
from ..memory.entities import Entities
from ..memory.event_rows import ScopedEventRows
from ..memory.events import EventStore
from ..memory.facts import Facts
from ..memory.indexes import MemoryIndex
from ..memory.lexical import LexicalIndex
from ..memory.pipeline import QueryPipeline, retrieval_config_from
from ..memory.rows import ScopedRows
from ..memory.storage import chat_index_coverage
from ..memory.summaries import Summaries
from ..memory.vectors import VectorMemory
from ..memory.views import Views
from ..proactive.budget import Budget
from ..proactive.store import ProactiveStore
from ..proactive.worker import ProactiveWorker
from ..providers.catalog import PROVIDERS
from ..providers.oauth import OAuthEngine, app_return
from ..providers.runtime import ProviderRuntime, verify_static_token
from ..providers.store import ProviderStore
from ..providers.types import ProviderError
from ..scheduler.jobs import FAILED, ScheduledAction, Scheduler
from ..secret_store import SecretStore
from ..settings_catalog import credential_for
from ..workspace.store import Workspace
from ..workspace.transfer import export_bundle, import_bundle, run_bundle
from .errors import VaultProtocolError
from .http import bearer_hash, wait_for_disconnect
from .lease_work import LeaseWork
from .limits import Buckets
from .policy import policy
from .runtime import STORAGE_ERRORS, VaultRuntime
from .schema import PANEL_ORIGINS, SHELL_ORIGIN, canonical_bytes, loads_strict
from .scope import KeyScope, VaultError
from .service import LeaseService
from .store import VaultStore

_TTL = 30
_PANEL_RESUME_PATHS = frozenset(
    {"/api/tasks", "/api/alerts", "/api/events", "/api/traces", "/api/memory/items"}
)
_PANEL_GRANT_WAIT = 12
_PROVIDER_WRITES = 16
_SCHEDULE_INTERVAL = 20
_REFRESH_INTERVAL = 60
LOCAL_ACTION_TOOLS = frozenset(
    {
        "workspace.remember",
        "workspace.rewrite",
        "workspace.promote",
        "workspace.finish_setup",
        "workspace.read",
        "workspace.search",
    }
)
ALERT_ACTION_TOOLS = frozenset({"alerts.list", "alerts.create", "alerts.update", "alerts.delete"})
log = logging.getLogger("aether.vault.work")


@dataclass(frozen=True)
class Read:
    use_case: str
    categories: tuple[str, ...]


_WORKSPACE = Read("panel.workspace", ("operations", "workspace"))
_ROUTES = {
    "/api/events": Read("panel.events", ("memory",)),
    "/api/audit": Read("panel.audit", ("operations",)),
    "/api/approvals": Read("panel.approvals", ("operations",)),
    "/api/workspace": _WORKSPACE,
    "/api/workspace/daily": _WORKSPACE,
    "/api/workspace/search": _WORKSPACE,
    "/api/profile": _WORKSPACE,
    "/api/tasks": Read("panel.tasks", ("operations",)),
    "/api/alerts": Read("panel.alerts", ("operations",)),
    "/api/proactive/tasks": Read("panel.proactive", ("operations",)),
    "/api/traces": Read("panel.traces", ("operations",)),
    "/api/policy": Read("panel.policy", ("operations",)),
    "/api/contacts": Read("panel.contacts", ("operations",)),
    "/api/settings/fields": Read("panel.credentials", ("credentials", "operations")),
    # the models a key reaches are read through the credential scope, so
    # these carry it — the granted use case is the one that permits it
    "/api/settings/models": Read("panel.credentials", ("credentials", "operations")),
    "/api/settings/personality": Read("panel.personality", ("operations",)),
    "/api/memory": Read("panel.people", ("memory",)),
    "/api/memory/items": Read("panel.memory_items", ("memory", "operations")),
    "/api/memory/overview": Read("panel.memory_overview", ("memory", "operations")),
    "/api/memory/claims": Read("panel.memory_claims", ("memory",)),
    "/v1/models": Read("panel.credentials", ("credentials", "operations")),
}
_MEDIA = Read("panel.media", ("operations", "media"))
_MEMORY_SEARCH = Read("panel.memory_search", ("memory", "operations"))
_PAGE_CACHE_PROBE = '"aether-page-cache-v1"'
_PAGE_REVISIONS = {
    "/api/settings/apps": ("config", "providers"),
    "/api/settings/fields": ("config", "providers"),
    "/api/settings/models": ("config", "providers"),
    "/api/settings/personality": ("personality",),
    "/api/workspace": ("config", "workspace"),
    "/api/profile": ("config", "workspace"),
    "/api/policy": ("config",),
    "/api/contacts": ("config", "providers"),
    "/api/events": ("events",),
    "/api/memory": ("people",),
    "/api/memory/items": ("config", "events", "memory"),
    "/api/memory/overview": ("config", "events", "memory", "alerts"),
    "/api/memory/claims": ("memory",),
    "/api/tasks": ("tasks",),
    "/api/proactive/tasks": ("tasks",),
    "/api/alerts": ("config", "alerts"),
    "/api/audit": ("audit",),
    "/api/traces": ("traces",),
    "/api/providers": ("config", "providers"),
}
_WORKSPACE_TRANSFERS = {
    "/api/workspace/export": ("panel_read", "panel.workspace_export"),
    "/api/workspace/import": ("panel_write", "panel.workspace_import"),
}
_MAX_TRANSFER_BODY = 32 * 1024 * 1024
# one pasted credential, or one forgotten — the value is read here so a bad
# one is refused before the phone is asked anything
_CREDENTIAL_PATH = re.compile(r"/api/settings/credentials/([^/]+)")
_PROVIDER_CLIENT_PATH = re.compile(r"/api/providers/([^/]+)/client")
_PROVIDER_TOKEN_PATH = re.compile(r"/api/providers/([^/]+)/token")
_CREDENTIAL_BODY = 8 * 1024
_PANEL_MUTATIONS = (
    ("PUT", r"/api/settings/personality", "personality_set"),
    ("PUT", r"/api/settings/fields/[^/]+", "setting_set"),
    ("DELETE", r"/api/settings/fields/[^/]+", "setting_reset"),
    ("POST", r"/api/contacts/(apps/[^/]+/)?allowlist", "contact_add"),
    ("DELETE", r"/api/contacts/(apps/[^/]+/)?allowlist", "contact_remove"),
    ("PUT", r"/api/contacts/(apps/[^/]+/)?mode", "contact_mode"),
    ("PATCH", r"/api/alerts/[0-9]+", "alert_toggle"),
    ("DELETE", r"/api/alerts/[0-9]+", "alert_delete"),
    ("POST", r"/api/approvals/[0-9]+/decide", "approval_decide"),
    ("POST", r"/api/proactive/tasks/[0-9]+/decide", "proactive_feedback"),
    ("POST", r"/api/memory/forget", "memory_forget"),
    ("POST", r"/api/profile/confirm", "profile_confirm"),
    ("PUT", r"/api/workspace/(identity|soul|agents|user|memory)", "workspace_save"),
)


def active_refs(service: LeaseService, categories: tuple[str, ...]) -> dict[str, int]:
    refs = {
        cat: ver
        for (cat, ver), state in service.installation.entries.items()
        if cat in categories and state == "active"
    }
    if refs.keys() != set(categories):
        raise VaultProtocolError("category_unavailable")
    return refs


@asynccontextmanager
async def optional_workspace_work(service, *, workspace_writes: int, refs, writes, **kwargs):
    workspace = next(
        (
            (cat, ver)
            for (cat, ver), state in service.installation.entries.items()
            if cat == "workspace" and state == "active"
        ),
        None,
    )
    async with AsyncExitStack() as stack:
        if workspace is not None and (
            not service.authorization
            or {"cat": workspace[0], "ver": workspace[1]} in service.authorization["refs"]
        ):
            try:
                task = await stack.enter_async_context(
                    service.work(
                        refs=(*refs, workspace),
                        writes={**writes, workspace: workspace_writes},
                        **kwargs,
                    )
                )
            except VaultProtocolError as exc:
                if (exc.code, exc.denial_reason) != ("denied", "bad_scope"):
                    raise
            else:
                yield task
                return
        yield await stack.enter_async_context(service.work(refs=refs, writes=writes, **kwargs))


class TransactionPool:
    """Use an existing fenced transaction with stores that take a pool."""

    def __init__(self, conn) -> None:
        self._conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self._conn

    def __getattr__(self, name):
        return getattr(self._conn, name)


async def _config_manager(pool, scope: KeyScope, ver: int, config_path: str | None):
    config = AppConfig() if config_path is None else load_config(config_path)
    setup_model = os.environ.get("AETHER_SETUP_EMBEDDING_MODEL")
    if config_path is None and setup_model:
        config.llm.embedding_model = embedding_model(setup_model) or "off"
        config.llm.embedding_custom_model = os.environ.get(
            "AETHER_SETUP_EMBEDDING_CUSTOM_MODEL", ""
        )
    manager = ConfigManager(
        ConfigOverrides.scoped(pool, scope, ver=ver),
        Settings.model_construct(),
        config,
        apply_live=False,
    )
    await manager.bootstrap()
    return config, manager


async def scoped_config(pool, scope: KeyScope, ver: int, config_path: str | None) -> AppConfig:
    config, _ = await _config_manager(pool, scope, ver, config_path)
    return config


async def _panel_memory(request: Request, pool, task: LeaseWork, config: AppConfig, refs):
    scope = task.scope
    ver = refs["memory"]
    index = MemoryIndex()
    lexical = LexicalIndex(hot_chunks=config.memory.hot_chunks, cold_batch=config.memory.cold_batch)
    task.finalizers.callback(index.clear)
    task.finalizers.callback(lexical.clear)
    path = request.url.path
    rows = ScopedEventRows(scope, ver=ver)
    if path == "/api/memory/items" and request.query_params.get("q", "").strip():
        await index.rebuild(pool, rows, hot_limit=config.memory.hot_events)
        await lexical.rebuild(pool, ScopedRows(scope, cat="memory", ver=ver))
    operations = refs.get("operations")
    audit = AuditLog.scoped(pool, scope, ver=operations) if operations is not None else None
    control = MemoryControl(
        pool=pool,
        cipher=None,
        audit=audit,
        events=EventStore.scoped(pool, scope, None, config.contacts, ver=ver),
        index=index,
        lexical=lexical,
        facts=Facts.scoped(pool, scope, ver=ver),
        commitments=Commitments.scoped(pool, scope, audit, ver=ver),
        summaries=Summaries.scoped(pool, scope, ver=ver),
        alerts=AlertStore.scoped(pool, scope, audit, ver=operations) if audit else None,
        memory=config.memory,
        panel_rows=rows,
    )
    if path == "/api/memory/overview":
        from .chat_memory import _INDEX, _QUERY, configured_route, permits

        selected = embedding_model(config.llm.embedding_model)
        stats = {
            "on": False,
            "model": selected,
            "status": "Off",
            "note": "Keyword search is available.",
        }
        route = configured_route(config)
        if selected and route is None:
            stats.update(
                status="Keyword search available",
                note="Configure the other embedding provider endpoint and model.",
            )
        if route is not None:
            connection = pool
            model_token = scope.token("embed.model", route.generation, version=ver)
            coverage = await chat_index_coverage(connection, model_token)
            stats.update(dict(coverage))
            if stats["last_indexed"] is not None:
                stats["last_indexed"] = stats["last_indexed"].isoformat()
            runtime = request.app.state.vault_runtime
            service = runtime.serving()
            if not permits(service, _INDEX) or not permits(service, _QUERY):
                stats.update(
                    status="Waiting for access", note="Allow search by meaning in Vault access."
                )
            elif route.provider != "custom" and not await SecretStore.contains_name(
                connection, route.credential
            ):
                stats.update(
                    status="Keyword search available",
                    note="Add the selected provider key in Settings.",
                )
            elif stats["eligible"] > stats["indexed"]:
                stats.update(
                    status="Indexing",
                    note="Keyword search is available while messages are indexed.",
                )
            elif stats["indexed"] == 0:
                stats.update(
                    status="Keyword search available", note="No bot messages have been indexed."
                )
            else:
                stats.update(
                    on=True, status="Ready", note="Search by meaning is ready for indexed messages."
                )
        control.semantic_status = stats
    return control


async def lock_workspace(conn) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(201112159, 11)")


async def scaffold_workspace(service: LeaseService) -> None:
    versions = active_refs(service, ("workspace",))
    ver = versions["workspace"]
    async with (
        service.work(
            operation="scheduled",
            use_case="workspace.scaffold",
            refs=versions.items(),
            ttl=_TTL,
            writes={("workspace", ver): Workspace.SCAFFOLD_WRITES},
        ) as task,
        task.transaction() as conn,
    ):
        await lock_workspace(conn)
        await Workspace.scoped(TransactionPool(conn), task.scope, ver=ver).ensure_scaffold()


class _DeferredSchedule(Exception):
    pass


class PanelOnlySurfaces(SurfaceFanout):
    panel_only = True

    async def present_approval(self, approval_id, ask):
        return None

    async def send_to_user(self, text, **kwargs):
        return {}


def local_action_agent(
    pool,
    scope,
    refs,
    config,
    *,
    events=None,
    filter_mail=False,
    alert_tools=False,
    prepare_reminder=None,
    alert_visible=None,
    chat_recall=None,
):
    ver = refs["operations"]
    audit = AuditLog.scoped(pool, scope, ver=ver)
    approvals = Approvals.scoped(pool, scope, audit, ver=ver)
    scheduler = Scheduler.scoped(pool, scope, audit, ver=ver)
    traces = Traces.scoped(pool, scope, ver=ver)
    surfaces = PanelOnlySurfaces()
    capture = CaptureRequestBox()
    workspace = (
        Workspace.scoped(pool, scope, ver=refs["workspace"])
        if "workspace" in refs and config.workspace.enabled
        else None
    )
    alerts = None
    if alert_tools:
        alerts = AlertEngine(
            config=config,
            store=AlertStore.scoped(pool, scope, audit, ver=ver),
            notifications=AlertNotifications.scoped(pool, scope, ver=ver),
            scheduler=scheduler,
            timezone=config.memory.default_timezone,
            locale=config.agent.locale,
            prepare_reminder=prepare_reminder,
            alert_visible=alert_visible,
        )
    tools = ToolRegistry(local_tools=LOCAL_ACTION_TOOLS | (ALERT_ACTION_TOOLS if alerts else set()))
    register_native_tools(
        registry=tools,
        events=None,
        entities=None,
        approvals=approvals,
        scheduler=scheduler,
        surfaces=surfaces,
        capture_box=capture,
        workspace=workspace,
        alerts=alerts,
        audit=audit,
        traces=traces,
    )
    if chat_recall is not None:
        from ..tools.model import ToolSpec

        async def recall(params):
            return await chat_recall(params["query"])

        tools.add_native(
            ToolSpec(
                id="memory.search",
                capability="memory",
                intent="search",
                summary="Search earlier messages in this conversation.",
                description="Find an older owner message from this conversation by topic or exact words.",
                aliases=("memory_search",),
                decision="allow",
                raw_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "topic or words to look up"},
                    },
                    "required": ["query"],
                },
            ),
            recall,
            scoped=True,
        )
    return AgentLoop(
        providers=None,
        tools=tools,
        policy=Policy(config.authz.rules),
        approvals=approvals,
        audit=audit,
        events=events,
        mail_filter=MailAllowlist(config.contacts, audit) if filter_mail else None,
        salience=None,
        context=None,
        scheduler=scheduler,
        surfaces=surfaces,
        capture_box=capture,
        config=config,
        workspace=workspace,
        traces=traces,
    ), tools


async def run_schedule(service: LeaseService, action_id: int, config_path: str | None) -> None:
    source = await Scheduler.pending_source(service._store.pool, action_id)
    if source is None:
        return
    job_id = sha256(
        service.installation.vault_id + b"scheduled" + action_id.to_bytes(8, "big")
    ).digest()[:16]
    fingerprint = sha256(source).digest()
    refs = active_refs(service, ("operations", "workspace"))
    operation_ver = refs["operations"]
    workspace_ver = refs["workspace"]
    try:
        async with (
            service.work(
                operation="scheduled",
                use_case="scheduler.local",
                refs=refs.items(),
                job_id=job_id,
                job_fingerprint=fingerprint,
                ttl=_TTL,
                writes={("operations", operation_ver): 8, ("workspace", workspace_ver): 4},
            ) as task,
            task.transaction() as conn,
        ):
            pool = TransactionPool(conn)
            audit = AuditLog.scoped(pool, task.scope, ver=operation_ver)
            scheduler = Scheduler.scoped(pool, task.scope, audit, ver=operation_ver)
            config = await scoped_config(pool, task.scope, operation_ver, config_path)
            agent, tools = local_action_agent(pool, task.scope, refs, config)

            async def execute(action: ScheduledAction) -> str:
                tool = tools.get(str(action.payload.get("tool", "")))
                if (
                    action.payload.get("type") != "tool"
                    or tool is None
                    or tool.spec.id not in LOCAL_ACTION_TOOLS
                ):
                    message = "This action is unavailable for unattended execution."
                    raise ScheduledTraceFailure(
                        action.label,
                        {
                            "result": message,
                            "is_error": True,
                            "calls": [],
                            "model_steps": [],
                            "chat_output": [],
                        },
                        message,
                    )
                if not config.workspace.enabled:
                    raise _DeferredSchedule()
                return await task.step(
                    lambda: agent.execute_scheduled(action, defer_failure_trace=True)
                )

            try:
                if await scheduler.lock_pending(action_id) and await scheduler.run_pending(
                    action_id, execute
                ):
                    await task.job.advance(conn, task.job.checkpoint, finished=True)
            except ScheduledTraceFailure as exc:
                await scheduler.mark(action_id, FAILED)
                await Traces.scoped(pool, task.scope, ver=operation_ver).create(
                    kind=SCHEDULED, label=exc.label, payload=exc.payload
                )
                await task.job.advance(conn, task.job.checkpoint, finished=True)
    except* _DeferredSchedule:
        pass


def _schedule_fence_lost(error: BaseException) -> bool:
    return isinstance(error, VaultProtocolError) and error.code in {"locked", "stale_generation"}


async def watch_schedules(runtime: VaultRuntime, pool, config_path: str | None) -> None:
    while True:
        await runtime.wait_for_scheduled_work(_SCHEDULE_INTERVAL)
        try:
            service = runtime.serving()
            for action_id in await Scheduler.due_ids(pool, service.installation.vault_id):
                if runtime.serving() is not service:
                    break
                work = asyncio.create_task(run_schedule(service, action_id, config_path))
                try:
                    await work
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    break
                except Exception as exc:
                    stopped = (
                        exc.subgroup(_schedule_fence_lost) is not None
                        if isinstance(exc, ExceptionGroup)
                        else _schedule_fence_lost(exc)
                    )
                    if service.closed or stopped:
                        break
                    log.warning("a scheduled request remains pending")
        except VaultProtocolError:
            continue
        except Exception:
            log.warning("a scheduled request remains pending")


class _StoredSecrets:
    """The paste store as a resolver, and as the panel's view of it.

    Values are read by name; the names and their last-changed times are what
    the credential rows show, so "stored" means stored here. The environment
    and any .env file are deliberately not consulted: a key that lives there
    is not one this page can replace or remove."""

    def __init__(self, store: SecretStore) -> None:
        self._store = store
        self.resolve = store.get

    async def known_names(self) -> set[str]:
        return await self._store.names()

    async def stamps(self) -> dict[str, Any]:
        return await self._store.stamps()


_SURFACE_TOKENS = {"telegram": "TELEGRAM_BOT_TOKEN", "discord": "DISCORD_BOT_TOKEN"}


def surface_setting(
    serving: Callable[[], LeaseService],
    pool,
    platform: str,
    config_path: str | None,
    *,
    fallback: str = "",
):
    """A callable an ingress worker asks for one surface's live setting.

    Both halves of that setting live where only a granted lease can read
    them — the toggle under operations, the token under credentials — so the
    worker asks through the same door every other reader uses, and gets a
    fresh answer on every resolve: a token pasted, replaced or removed in the
    panel is picked up without anyone restarting anything.

    A stored token answers to the surface's toggle, because nothing else
    switches a pasted one. An environment token is the operator's own switch
    and keeps the surface listening when the store has nothing (and when the
    vault cannot answer at all), which is exactly how it behaved before any of
    this could be stored."""

    async def stored() -> tuple[bool, str]:
        service = serving()
        refs = active_refs(service, ("credentials", "operations"))
        async with service.work(
            operation="approved_dispatch",
            use_case=f"ingress.{platform}",
            refs=refs.items(),
            ttl=_TTL,
            grant_wait=_PANEL_GRANT_WAIT,
        ) as task:
            config = await task.step(
                lambda: scoped_config(pool, task.scope, refs["operations"], config_path)
            )
            if not getattr(config.messaging, platform).enabled:
                return False, ""
            secrets = SecretStore.scoped(pool, task.scope, ver=refs["credentials"])
            token = await task.step(lambda: secrets.get(_SURFACE_TOKENS[platform]))
            return True, token or ""

    snapshot: tuple[object, tuple[int, int], tuple[bool, str]] | None = None

    async def setting() -> tuple[bool, str]:
        nonlocal snapshot
        try:
            service = serving()
            service._require_authorization()
            changes = service._boot.panel_changes or {}
            revision = (changes.get("providers", 0), changes.get("config", 0))
            if snapshot is not None and snapshot[:2] == (service, revision):
                return snapshot[2]
            enabled, token = await stored()
            value = (enabled, token) if token else ((True, fallback) if fallback else (enabled, ""))
            snapshot = (service, revision, value)
            return value
        except (VaultError, VaultProtocolError, *STORAGE_ERRORS):
            snapshot = None
            if not fallback:
                raise
            return True, fallback

    return setting


async def refresh_provider(service: LeaseService, pool, provider_key: str) -> None:
    provider = next((item for item in PROVIDERS if item.key == provider_key), None)
    if provider is None or not provider.token_endpoint:
        return
    refs = active_refs(service, ("credentials",))
    ver = refs["credentials"]
    async with service.work(
        operation="approved_dispatch",
        use_case="provider.refresh",
        refs=refs.items(),
        writes={("credentials", ver): 3},
        ttl=_TTL,
    ) as task:
        http = httpx.AsyncClient(follow_redirects=False, trust_env=False)
        task.resources.push_async_callback(http.aclose)
        secrets = _StoredSecrets(SecretStore.scoped(pool, task.scope, ver=ver))
        async with task.transaction() as conn:
            store = ProviderStore.scoped(TransactionPool(conn), task.scope, ver=ver)
            oauth = OAuthEngine(store=store, resolver=secrets, http=http, audit=None)
            connection = await store.get(provider_key)
            if (
                connection is None
                or not connection.refresh_token
                or not await oauth.client_configured(provider)
                or not await store.claim_refresh(provider_key)
            ):
                return
        # The attempt is durable. A revocation or crash leaves an ambiguous
        # refresh parked instead of replaying a potentially rotated token.
        async with task.transaction() as conn:
            store = ProviderStore.scoped(TransactionPool(conn), task.scope, ver=ver)
            oauth = OAuthEngine(store=store, resolver=secrets, http=http, audit=None)
            try:
                await oauth.refresh(provider, connection)
            except ProviderError:
                await store.set_status(provider_key, "reauth_required", "Sign-in needs attention.")


async def watch_provider_refresh(runtime: VaultRuntime, pool) -> None:
    while True:
        try:
            service = runtime.serving()
            authorization = service._require_authorization()
            due = (
                await ProviderStore.refresh_due(pool)
                if "provider.refresh" in authorization["use_cases"]
                else []
            )
            for provider_key in due:
                work = asyncio.create_task(refresh_provider(service, pool, provider_key))
                try:
                    await work
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    break
        except VaultProtocolError:
            pass
        except Exception:
            log.warning("a provider refresh remains pending")
        await runtime.wait_for_scheduled_work(_REFRESH_INTERVAL)


async def poll_mail(service: LeaseService, bucket: int, config_path: str | None) -> None:
    refs = active_refs(service, ("credentials", "memory", "operations"))
    fingerprint = sha256(f"mail poll:{bucket}".encode()).digest()
    job = sha256(service.installation.vault_id + fingerprint).digest()[:16]
    async with (
        service.work(
            operation="approved_dispatch",
            use_case="provider.poll",
            refs=refs.items(),
            writes={
                (cat, version): 256 if cat == "memory" else 32 for cat, version in refs.items()
            },
            ttl=30,
            job_id=job,
            job_fingerprint=fingerprint,
        ) as work,
        work.transaction() as conn,
    ):
        pool = TransactionPool(conn)
        ops = refs["operations"]
        cred = refs["credentials"]
        config = await scoped_config(pool, work.scope, ops, config_path)
        audit = AuditLog.scoped(pool, work.scope, ver=ops)
        secrets = _StoredSecrets(SecretStore.scoped(pool, work.scope, ver=cred))
        store = ProviderStore.scoped(pool, work.scope, ver=cred)
        events = EventStore.scoped(pool, work.scope, audit, config.contacts, ver=refs["memory"])
        agent, tools = local_action_agent(
            pool, work.scope, refs, config, events=events, filter_mail=True
        )
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as http:
            oauth = OAuthEngine(store=store, resolver=secrets, http=http, audit=audit)
            providers = ProviderRuntime(
                definitions=[provider for provider in PROVIDERS if provider.key == "google"],
                store=store,
                oauth=oauth,
                http=http,
                registry=tools,
                audit=audit,
                resolver=secrets,
                config=config,
                public_base_url=service.installation.origin or "",
                refresh_in_request=False,
            )
            for result in await work.step(providers.poll_due):
                await agent._consume_poll_result(result)
                await providers.commit_poll(result)
        await work.job.advance(conn, work.job.checkpoint, finished=True)


async def watch_provider_polls(runtime: VaultRuntime, pool, config_path: str | None) -> None:
    settled_bucket = None
    while True:
        bucket = int(time()) // 300
        if bucket != settled_bucket:
            try:
                service = runtime.serving()
                auth = service._require_authorization()
                if "provider.poll" in auth["use_cases"] and await ProviderStore.mail_poll_ready(
                    pool
                ):
                    work = asyncio.create_task(poll_mail(service, bucket, config_path))
                    try:
                        await work
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling():
                            raise
                    except VaultProtocolError as exc:
                        if exc.code == "conflict":
                            settled_bucket = bucket
                    else:
                        settled_bucket = bucket
            except (VaultError, VaultProtocolError, *STORAGE_ERRORS):
                pass
        await runtime.wait_for_scheduled_work(30)


def _embedding_http() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=10.0)


class _SearchEmbedder:
    """The configured processor can receive the admitted panel query only."""

    def __init__(
        self,
        service: LeaseService,
        pool,
        route: EmbeddingRoute | str,
        panel_token_hash: bytes,
        query: str,
    ) -> None:
        if isinstance(route, str):
            route = embedding_route(route)
        if route is None:
            raise VaultProtocolError("bad_scope")
        self.model = route.generation
        self.dims = route.dims
        self._route = route
        self._service = service
        self._pool = pool
        self._panel_token_hash = panel_token_hash
        self._query = query
        self._body = route.body(query, "query")

    async def embed(self, texts, task="query"):
        if task != "query" or texts != [self._query]:
            raise VaultProtocolError("bad_scope")
        versions = active_refs(self._service, ("credentials",))
        async with self._service.work(
            operation="approved_dispatch",
            use_case="memory.embed_query",
            refs=versions.items(),
            ttl=_TTL,
        ) as dispatch:
            store = SecretStore.scoped(self._pool, dispatch.scope, ver=versions["credentials"])
            key = await dispatch.step(lambda: store.get(self._route.credential))
            if not key and self._route.provider != "custom":
                return []
            client = await dispatch.resources.enter_async_context(_embedding_http())
            for attempt in range(3):
                async with dispatch.transaction() as conn:
                    await _require_delivery_session(conn, self._panel_token_hash, self._service)
                    response = await client.send(
                        httpx.Request(
                            "POST",
                            self._route.url,
                            json=self._body,
                            headers=self._route.headers(key or ""),
                        ),
                        follow_redirects=False,
                    )
                if response.is_success:
                    from .chat_memory import checked_embedding

                    return [checked_embedding(self._route, response.json())]
                if response.status_code != 429 or attempt == 2:
                    raise ModelProviderError("embedding request failed")
                await asyncio.sleep(1)


def _require_panel_binding(session, service: LeaseService) -> None:
    if session is None:
        raise VaultProtocolError("unauthorized")
    if session["state"] != "available":
        raise VaultProtocolError("locked")
    item = service.installation
    binding = (session["vault_id"], session["device_id"], session["epoch"], session["generation"])
    if binding != (item.vault_id, item.device_id, item.epoch, item.generation):
        raise VaultProtocolError("stale_generation")


async def _require_delivery_session(conn, token_hash: bytes, service: LeaseService) -> None:
    session = await VaultStore(TransactionPool(conn)).active_session(
        token_hash, "panel", for_delivery=True
    )
    _require_panel_binding(session, service)


async def memory_search(
    service: LeaseService,
    pool,
    reader: LeaseWork,
    config: AppConfig,
    query: str,
    panel_token_hash: bytes,
) -> str:
    versions = active_refs(service, ("memory",))
    ver = versions["memory"]
    async with service.work(
        operation="index", use_case="memory.search_index", refs=versions.items(), ttl=_TTL
    ) as index_task:
        index = MemoryIndex()
        lexical = LexicalIndex(
            hot_chunks=config.memory.hot_chunks, cold_batch=config.memory.cold_batch
        )
        from .chat_memory import configured_route

        route = configured_route(config)
        embedder = (
            _SearchEmbedder(service, pool, route, panel_token_hash, query.strip())
            if route is not None
            else None
        )
        vectors = VectorMemory.scoped(pool, index_task.scope, embedder, ver=ver)
        index_task.finalizers.callback(index.clear)
        index_task.finalizers.callback(lexical.clear)
        index_task.finalizers.callback(vectors.clear_cache)
        event_rows = ScopedEventRows(index_task.scope, ver=ver)
        await index_task.step(
            lambda: index.rebuild(pool, event_rows, hot_limit=config.memory.hot_events)
        )
        await index_task.step(
            lambda: lexical.rebuild(pool, ScopedRows(index_task.scope, cat="memory", ver=ver))
        )
        await index_task.step(
            lambda: vectors.load_cache(max_chunks=config.memory.vector_cache_max_chunks)
        )
        reader.scope.require("memory", ver)
        audit = AuditLog.scoped(pool, reader.scope, ver=dict(reader.scope.refs)["operations"])
        views = Views(
            index,
            Commitments.scoped(pool, reader.scope, audit, ver=ver),
            facts=Facts.scoped(pool, reader.scope, ver=ver),
            pool=pool,
            event_rows=event_rows,
            timezone=config.memory.default_timezone,
            cold_batch=config.memory.cold_batch,
            core_facts_chars=config.memory.core_facts_chars,
        )
        pipeline = QueryPipeline(
            lexical=lexical,
            index=index,
            views=views,
            vectors=vectors,
            summaries=Summaries.scoped(pool, reader.scope, ver=ver),
            cfg=retrieval_config_from(config.memory),
            timezone=config.memory.default_timezone,
        )
        return await reader.step(lambda: index_task.step(lambda: pipeline.search_text(query)))


async def _run_private(work, *, cancel_on_disconnect: Request | None = None) -> None:
    worker = asyncio.create_task(work)
    disconnect = (
        asyncio.create_task(wait_for_disconnect(cancel_on_disconnect))
        if cancel_on_disconnect is not None
        else None
    )
    try:
        if disconnect is not None:
            await asyncio.wait((worker, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if disconnect.done() and not worker.done():
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
                return
        await worker
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            if not worker.done():
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
            raise
        raise VaultProtocolError("locked") from None
    finally:
        if disconnect is not None:
            disconnect.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect


class PrivateRoutes:
    def __init__(self, app: ASGIApp, *, config_path: str | None) -> None:
        self.app = app
        self.config_path = config_path
        rules = policy()
        self._credential_attempts = Buckets(rules.rate_per_minute, rules.rate_burst, monotonic)

    def _page_etag(self, request: Request, service: LeaseService) -> str | None:
        dependencies = _PAGE_REVISIONS.get(request.url.path)
        validator = request.headers.get("if-none-match", "")
        if (
            dependencies is None
            or request.method != "GET"
            or (
                validator != _PAGE_CACHE_PROBE
                and not re.fullmatch(r'"aether-page-cache-v1-[0-9a-f]{64}"', validator)
            )
            or "refresh" in request.query_params
        ):
            return None
        live_inputs = None
        if request.url.path == "/api/settings/apps":
            state = request.app.state
            if (
                getattr(state, "tools", None) is not None
                or getattr(state, "resolver", None) is not None
            ):
                return None
            live_inputs = getattr(state, "screen_vision", None) is not None
        config_stamp = None
        if "config" in dependencies and self.config_path is not None:
            try:
                stat = Path(self.config_path).stat()
                config_stamp = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns)
            except OSError:
                return None
        query = request.url.query
        if (
            request.url.path in _PANEL_RESUME_PATHS
            and request.query_params.get("_panel_resume") == "1"
        ):
            query = "&".join(part for part in query.split("&") if part != "_panel_resume=1")
        resource = repr((request.url.path, query, config_stamp, live_inputs))
        return service.panel_etag(dependencies, resource)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket" and scope["path"] == "/ws":
            from .panel_ingress import panel_socket

            await panel_socket(scope, receive, send)
            return
        if (
            scope["type"] == "http"
            and scope["method"] == "GET"
            and (scope["path"].startswith("/api/oauth/"))
        ):
            # A provider sign-in returns to a browser that holds no panel
            # session. The single-use OAuth state is the authorization; the
            # exchange still runs under an owner-granted credential lease.
            await self._oauth_return(scope, receive, send)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path.startswith("/api/workbench/"):
            await JSONResponse({"code": "unavailable"}, status_code=503)(scope, receive, send)
            return
        if path.startswith("/api/v1/vault/") or not (
            path.startswith("/api/") or path.startswith("/v1/")
        ):
            await self.app(scope, receive, send)
            return
        await self._private(scope, receive, send)

    async def _private(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request({**scope, "state": dict(scope.get("state", {}))}, receive)
        sent = False
        started = monotonic()
        etag = None

        async def track(message: Message) -> None:
            nonlocal sent
            if message["type"] == "http.response.start":
                sent = True
                if (
                    message["status"] == 200
                    and request.url.path in _PANEL_RESUME_PATHS
                    and request.query_params.get("_panel_resume") == "1"
                ):
                    message["headers"].append(
                        (b"x-aether-vault-epoch", str(service.installation.epoch).encode("ascii"))
                    )
                    auth = service.authorization
                    if auth is not None:
                        message["headers"].append(
                            (b"x-aether-vault-access", f"{auth['sequence']}-active".encode("ascii"))
                        )
                if etag and message["status"] == 200:
                    message["headers"] = [
                        (key, value)
                        for key, value in message["headers"]
                        if key not in {b"etag", b"cache-control"}
                    ] + [(b"etag", etag.encode("ascii")), (b"cache-control", b"no-store")]
            await send(message)

        try:
            token = bearer_hash(request)
            runtime: VaultRuntime | None = getattr(request.app.state, "vault_runtime", None)
            if runtime is None:
                raise VaultProtocolError("unavailable")
            session = await runtime.store.active_session(token, "panel")
            if session is None:
                raise VaultProtocolError("unauthorized")
            if session["state"] != "available":
                raise VaultProtocolError("locked")
            service = runtime.serving()
            origins = request.headers.getlist("origin")
            if (
                origins
                and origins != [service.installation.origin]
                and origins[0] not in PANEL_ORIGINS
            ):
                raise VaultProtocolError("unauthorized")
            _require_panel_binding(session, service)
            etag = self._page_etag(request, service)
            if etag and request.headers.get("if-none-match") == etag:
                async with service._fence() as conn:
                    await _require_delivery_session(conn, token, service)
                    if self._page_etag(request, service) == etag:
                        await Response(
                            status_code=304, headers={"ETag": etag, "Cache-Control": "no-store"}
                        )(request.scope, receive, track)
                        return
                etag = self._page_etag(request, service)

            if request.method == "POST" and request.url.path == "/api/media":
                await self._upload(request, service, token, receive, track)
                return

            if request.method == "POST" and request.url.path in _WORKSPACE_TRANSFERS:
                await _run_private(
                    self._transfer_workspace(request, service, token, receive, track)
                )
                return

            provider_client = (
                _PROVIDER_CLIENT_PATH.fullmatch(request.url.path)
                if request.method == "PUT"
                else None
            )
            if provider_client is not None:
                await _run_private(
                    self._provider_client(
                        request, service, provider_client.group(1), token, receive, track
                    )
                )
                return

            provider_token = (
                _PROVIDER_TOKEN_PATH.fullmatch(request.url.path)
                if request.method == "POST"
                else None
            )
            if provider_token is not None:
                await _run_private(
                    self._provider_token(
                        request, service, provider_token.group(1), token, receive, track
                    )
                )
                return

            if request.url.path == "/api/settings/apps" or request.url.path.startswith(
                "/api/providers"
            ):
                write = request.method != "GET" and not request.url.path.endswith("/drive/files")
                work = self._providers(request, service, token, receive, track, write=write)
                if request.method == "GET" and request.url.path in {
                    "/api/settings/apps",
                    "/api/providers",
                }:
                    await _run_private(work, cancel_on_disconnect=request)
                else:
                    await work
                return

            credential = _CREDENTIAL_PATH.fullmatch(request.url.path)
            if credential is not None and request.method in {"PUT", "DELETE"}:
                await _run_private(
                    self._credential(request, service, credential.group(1), token, receive, track)
                )
                return

            for method, pattern, mutation in _PANEL_MUTATIONS:
                if request.method == method and re.fullmatch(pattern, request.url.path):
                    await _run_private(
                        self._panel_write(request, service, mutation, token, receive, track)
                    )
                    return

            read = _ROUTES.get(request.url.path) if request.method == "GET" else None
            if request.method == "GET" and re.fullmatch(r"/api/traces/[0-9]+", request.url.path):
                read = _ROUTES["/api/traces"]
            if request.method == "POST" and request.url.path == "/api/memory/search":
                read = _MEMORY_SEARCH
            if request.method == "GET" and request.url.path.startswith("/api/media/"):
                read = _MEDIA
            if read is None:
                raise VaultProtocolError("category_unavailable")

            await _run_private(
                self._read(request, service, read, token, receive, track, started),
                cancel_on_disconnect=request
                if request.method == "GET" and read != _MEDIA
                else None,
            )
        except VaultProtocolError as exc:
            if sent:
                raise
            await JSONResponse(
                exc.payload(), status_code=exc.status, headers={"Cache-Control": "no-store"}
            )(scope, receive, send)
        except STORAGE_ERRORS:
            if sent:
                raise
            await JSONResponse(
                {"code": "unavailable"}, status_code=503, headers={"Cache-Control": "no-store"}
            )(scope, receive, send)

    async def _transfer_workspace(
        self, request: Request, service: LeaseService, token: bytes, receive: Receive, send: Send
    ) -> None:
        operation, use_case = _WORKSPACE_TRANSFERS[request.url.path]
        importing = operation == "panel_write"
        fields = {"passphrase", "gesture", "bundle"} if importing else {"passphrase", "gesture"}
        try:
            body = loads_strict(
                b"".join([chunk async for chunk in bounded_body(request, _MAX_TRANSFER_BODY)])
            )
        except (HTTPException, VaultProtocolError):
            raise VaultProtocolError("malformed") from None
        if (
            not isinstance(body, dict)
            or body.keys() != fields
            or body["gesture"] is not True
            or not isinstance(body["passphrase"], str)
            or not body["passphrase"]
        ):
            raise VaultProtocolError("bad_field")
        passphrase = body["passphrase"]
        try:
            passphrase.encode("utf-8")
        except UnicodeEncodeError:
            raise VaultProtocolError("bad_field") from None
        files = {}
        if importing:
            try:
                bundle = base64.b64decode(body["bundle"], validate=True)
                files = await run_bundle(import_bundle, bundle, passphrase)
                Workspace.validate_import(files, trusted=True)
            except (CryptoError, ValueError, TypeError):
                raise VaultProtocolError("bad_field") from None
        refs = active_refs(service, _WORKSPACE.categories)
        ver = refs["workspace"]
        writes = {("workspace", ver): 2 * len(files)} if files else {}
        pool = request.app.state.pool
        try:
            async with service.work(
                operation=operation, use_case=use_case, refs=refs.items(), ttl=_TTL, writes=writes
            ) as task:
                config = await task.step(
                    lambda: scoped_config(pool, task.scope, refs["operations"], self.config_path)
                )
                if not config.workspace.enabled:
                    raise VaultProtocolError("category_unavailable")
                async with task.transaction() as conn:
                    await _require_delivery_session(conn, token, service)
                    workspace = Workspace.scoped(TransactionPool(conn), task.scope, ver=ver)
                    if importing:
                        written = await workspace.import_files(files, trusted=True)
                        await _require_delivery_session(conn, token, service)
                    else:
                        files = await workspace.export_files()
                if importing:
                    response = JSONResponse({"ok": True, "files": written})
                else:
                    encrypted = await task.step(
                        lambda: run_bundle(export_bundle, files, passphrase)
                    )
                    response = Response(
                        encrypted,
                        media_type="application/octet-stream",
                        headers={
                            "Content-Disposition": 'attachment; filename="aether-workspace.aeth"'
                        },
                    )
                async with task.transaction() as conn:
                    await _require_delivery_session(conn, token, service)
                    await response(request.scope, receive, send)
        except* (VaultError, VaultProtocolError, *STORAGE_ERRORS) as exc:
            for error in exc.exceptions:
                if isinstance(error, VaultProtocolError):
                    raise error from None
            raise VaultProtocolError("category_unavailable") from None

    async def _upload(
        self, request: Request, service: LeaseService, token: bytes, receive: Receive, send: Send
    ) -> None:
        from .ingress import TransportDelivery

        ids = request.headers.getlist("idempotency-key")
        try:
            upload_id = UUID(ids[0]) if len(ids) == 1 else None
        except ValueError:
            raise VaultProtocolError("bad_field") from None
        if upload_id is None or upload_id.version != 4 or str(upload_id) != ids[0]:
            raise VaultProtocolError("bad_field")
        try:
            data, filename, _, note = await read_upload(request)
        except HTTPException:
            raise VaultProtocolError("malformed") from None
        delivery = TransportDelivery(
            sha256(b"web:upload:" + upload_id.bytes).digest(),
            {
                "source": "web",
                "source_id": f"web:upload:{upload_id}",
                "chat_ref": "web",
                "text": note,
                "attachments": [{"filename": filename, "length": len(data)}],
            },
            len(data),
        )

        async def authenticate():
            return delivery

        async def authorize(conn, vault):
            if not await VaultStore.lock_ingress_installation(conn, vault):
                raise VaultProtocolError("unauthorized")
            await _require_delivery_session(conn, token, service)

        async def stream():
            yield data

        await request.app.state.ingress.accept(stream(), authenticate, authorize=authorize)
        await JSONResponse({"accepted": True}, status_code=202)(request.scope, receive, send)

    async def _read(
        self,
        request: Request,
        service: LeaseService,
        read: Read,
        token: bytes,
        receive: Receive,
        send: Send,
        started: float,
    ) -> None:
        refs = active_refs(service, read.categories)
        pool = request.app.state.pool
        requested = set(refs.items())
        grant_started = monotonic()
        read_started = None
        try:
            if read.use_case == "panel.audit":
                from ..api.routes import _page_limit

                try:
                    page = _page_limit(int(request.query_params.get("limit", "100")), default=100)
                    offset = int(request.query_params.get("offset", "0"))
                except ValueError:
                    raise VaultProtocolError("bad_field") from None
                requested.update(
                    ("operations", ver) for ver in await audit_page_versions(pool, page, offset)
                )
            opaque_id = request.headers.get("idempotency-key")
            admission_id = None
            binding = None
            if opaque_id is not None:
                try:
                    value = UUID(opaque_id)
                except (ValueError, AttributeError):
                    raise VaultProtocolError("bad_field") from None
                if value.version != 4 or str(value) != opaque_id:
                    raise VaultProtocolError("bad_field")
                admission_id = hmac_digest(token, b"panel view" + value.bytes, "sha256")[:16]
                binding = hmac_digest(
                    token,
                    canonical_bytes([request.url.path, list(request.query_params.multi_items())]),
                    "sha256",
                )
            async with service.work(
                operation="panel_read",
                use_case=read.use_case,
                refs=requested,
                ttl=_TTL,
                grant_wait=_PANEL_GRANT_WAIT,
                admission_id=admission_id,
                job_fingerprint=binding,
            ) as task:
                read_started = monotonic()
                request.state.vault_owner = True
                if read.use_case == "panel.credentials":
                    config, manager = await task.step(
                        lambda: _config_manager(
                            pool, task.scope, refs["operations"], self.config_path
                        )
                    )
                    request.state.config_manager = manager
                    if "credentials" in refs:
                        # the page's credential rows are names and timestamps
                        # out of the credential store — they ride the same
                        # granted lease as everything else, so the section
                        # is available exactly when the phone granted it
                        secrets = SecretStore.scoped(pool, task.scope, ver=refs["credentials"])
                        request.state.secrets = secrets
                        request.state.resolver = _StoredSecrets(secrets)
                elif "operations" in refs and read.use_case not in {
                    "panel.audit",
                    "panel.tasks",
                    "panel.approvals",
                    "panel.traces",
                    "panel.proactive",
                    "panel.personality",
                }:
                    config = await task.step(
                        lambda: scoped_config(
                            pool, task.scope, refs["operations"], self.config_path
                        )
                    )
                else:
                    config = AppConfig()
                request.state.config = config

                if request.url.path == "/api/workspace" and config.workspace.enabled:
                    workspace = Workspace.scoped(pool, task.scope, ver=refs["workspace"])
                    if await task.step(workspace.scaffold_pending):
                        await task.step(lambda: scaffold_workspace(service))

                response_start: Message | None = None

                async def guarded(message: Message) -> None:
                    nonlocal response_start
                    if read != _MEDIA and message["type"] == "http.response.start":
                        response_start = message
                        return
                    async with task.transaction() as conn:
                        await _require_delivery_session(conn, token, service)
                        start = response_start
                        if message["type"] == "http.response.start":
                            start = message
                        if start is not None:
                            timing = (
                                f"admission;dur={(grant_started - started) * 1000:.0f}, "
                                f"grant;dur={(read_started - grant_started) * 1000:.0f}, "
                                f"read;dur={(monotonic() - read_started) * 1000:.0f}"
                            )
                            start["headers"] = [
                                (k, v)
                                for k, v in start["headers"]
                                if k not in {b"etag", b"cache-control", b"server-timing"}
                            ] + [
                                (b"cache-control", b"no-store"),
                                (b"server-timing", timing.encode("ascii")),
                            ]
                        if response_start is not None:
                            await send(response_start)
                            response_start = None
                        await send(message)

                endpoint = await self._endpoint(request, service, task, config, refs, token)
                await endpoint(receive, guarded)
        except* (VaultError, VaultProtocolError, *STORAGE_ERRORS) as exc:
            for error in exc.exceptions:
                if isinstance(error, VaultProtocolError):
                    raise error from None
            raise VaultProtocolError("category_unavailable") from None
        finally:
            finished = monotonic()
            log.info(
                PANEL_TIMING,
                int((grant_started - started) * 1000),
                int(((read_started or finished) - grant_started) * 1000),
                int((finished - read_started) * 1000) if read_started else 0,
                read_started is not None,
            )
            request.scope.pop("state", None)

    async def _run_credential_write(
        self,
        request: Request,
        service: LeaseService,
        token: bytes,
        *,
        use_case: str,
        cred_writes: int,
        op_writes: int,
        label: str,
        work: Callable[[Any, LeaseWork, dict[str, int]], Awaitable[dict[str, Any]]],
        receive: Receive,
        send: Send,
    ) -> None:
        refs = active_refs(service, ("credentials", "operations"))
        writes: dict[tuple[str, int], int] = {("operations", refs["operations"]): op_writes}
        if cred_writes > 0:
            writes[("credentials", refs["credentials"])] = cred_writes
        permits = request.app.state.vault_runtime.credential_permits
        material = getattr(request.state, "credential_material", None)
        digest = hmac_digest(
            token, canonical_bytes([request.method, request.url.path, use_case, material]), "sha256"
        )
        permit = await permits.request(
            service, session=token, digest=digest, use_case=use_case, label=label
        )
        committed = False
        try:
            async with service.permitted_work(
                permit,
                use_case=use_case,
                refs=refs.items(),
                ttl=_TTL,
                writes=writes,
                grant_wait=_PANEL_GRANT_WAIT,
            ) as task:
                async with task.transaction() as conn:
                    await _require_delivery_session(conn, token, service)
                    await permits.complete(conn, permit)
                    payload = await work(conn, task, refs)
                    await _require_delivery_session(conn, token, service)
                committed = True
                response = JSONResponse(payload, headers={"Cache-Control": "no-store"})
                async with task.transaction() as conn:
                    await _require_delivery_session(conn, token, service)
                    await response(request.scope, receive, send)
        except* (VaultError, VaultProtocolError, *STORAGE_ERRORS) as exc:
            for error in exc.exceptions:
                if isinstance(error, VaultProtocolError):
                    raise error from None
            raise VaultProtocolError("category_unavailable") from None
        finally:
            request.scope.pop("state", None)
            if committed:
                await permits.finish(permit)

    async def _credential(
        self,
        request: Request,
        service: LeaseService,
        name: str,
        token: bytes,
        receive: Receive,
        send: Send,
    ) -> None:
        """One credential pasted or removed, approved on the phone.

        The order is the point: the name, the value's shape, the rate limit
        and the live check all come before any lease, so a typo costs a
        plain refusal and nothing else — the phone is only asked once the
        value is worth keeping. Then the write itself runs under a granted
        ``credential_write`` lease, which is the owner's fresh approval and
        the only key that can open the store at all."""
        from ..api.routes import apply_credential

        spec = credential_for(name)
        if spec is None:
            raise VaultProtocolError("bad_field")
        remove = request.method == "DELETE"
        value = "" if remove else await self._credential_value(request)
        if not remove and is_missing(value):
            raise VaultProtocolError("bad_field")
        if not self._credential_attempts.take(token):
            raise VaultProtocolError("rate_limited")
        if not remove:
            problem = await probe_credential(spec, value)
            if problem:
                # the check's own sentence explains it to the log; the caller
                # gets the closed code and nothing else. A sentence that
                # echoed the value is replaced, so the rule holds even if a
                # provider ever quotes back what it was sent.
                log.info(
                    "%s was not accepted: %s",
                    spec.name,
                    "the value was not accepted" if value in problem else problem,
                )
                raise VaultProtocolError("bad_field")

        async def apply_write(conn, task: LeaseWork, refs: dict[str, int]) -> dict[str, Any]:
            tx = TransactionPool(conn)
            state = request.state
            state.vault_owner = True
            state.audit = AuditLog.scoped(tx, task.scope, ver=refs["operations"])
            state.secrets = SecretStore.scoped(tx, task.scope, ver=refs["credentials"])
            state.resolver = _StoredSecrets(state.secrets)
            state.config, state.config_manager = await _config_manager(
                tx, task.scope, refs["operations"], self.config_path
            )
            return await apply_credential(request, spec, value, remove=remove)

        await self._run_credential_write(
            request,
            service,
            token,
            use_case="panel.credential_remove" if remove else "panel.credential_set",
            label=f"{'Remove' if remove else 'Save'} {spec.name.replace('_', ' ').title()}",
            cred_writes=0 if remove else 1,
            op_writes=1 if remove else 2,
            work=apply_write,
            receive=receive,
            send=send,
        )

    async def _strict_json_body(self, request: Request) -> dict[str, Any]:
        """Strict JSON object parser for write-only credential endpoints."""
        content_type = request.headers.get("content-type", "").partition(";")[0].lower()
        if content_type != "application/json":
            raise VaultProtocolError("bad_field")
        try:
            body = loads_strict(
                b"".join([chunk async for chunk in bounded_body(request, _CREDENTIAL_BODY)])
            )
        except (HTTPException, VaultProtocolError):
            raise VaultProtocolError("bad_field") from None
        if not isinstance(body, dict):
            raise VaultProtocolError("bad_field")
        request.state.credential_material = body
        return body

    async def _credential_value(self, request: Request) -> str:
        """The pasted value, or a closed refusal for anything else — the
        credential route's own reading of a hand-written body."""
        body = await self._strict_json_body(request)
        if set(body) != {"value"} or not isinstance(body["value"], str):
            raise VaultProtocolError("bad_field")
        return body["value"].strip()

    async def _provider_client(
        self,
        request: Request,
        service: LeaseService,
        provider_key: str,
        token: bytes,
        receive: Receive,
        send: Send,
    ) -> None:
        """OAuth client ID and secret saved under owner credential_write consent."""
        provider = next((item for item in PROVIDERS if item.key == provider_key), None)
        if provider is None or not provider.client_id_name or not provider.client_secret_name:
            raise VaultProtocolError("bad_field")
        body = await self._strict_json_body(request)
        if (
            set(body) != {"client_id", "client_secret"}
            or not isinstance(body["client_id"], str)
            or not isinstance(body["client_secret"], str)
        ):
            raise VaultProtocolError("bad_field")
        client_id = body["client_id"].strip()
        client_secret = body["client_secret"].strip()
        if not client_id or not client_secret or is_missing(client_id) or is_missing(client_secret):
            raise VaultProtocolError("bad_field")
        if not self._credential_attempts.take(token):
            raise VaultProtocolError("rate_limited")

        async def save(conn, task: LeaseWork, refs: dict[str, int]) -> dict[str, Any]:
            runtime, http = await self._provider_runtime(request, conn, task, service, refs)
            try:
                return await runtime.save_client(provider_key, client_id, client_secret)
            except ProviderError:
                raise VaultProtocolError("category_unavailable") from None
            finally:
                await http.aclose()

        await self._run_credential_write(
            request,
            service,
            token,
            use_case="panel.credential_set",
            label="Save connected account app credentials",
            cred_writes=2,
            op_writes=1,
            work=save,
            receive=receive,
            send=send,
        )

    async def _provider_token(
        self,
        request: Request,
        service: LeaseService,
        app_key: str,
        token: bytes,
        receive: Receive,
        send: Send,
    ) -> None:
        """Static provider token checked up front, then saved under credential_write."""
        provider = next(
            (item for item in PROVIDERS if any(app.key == app_key for app in item.apps)),
            None,
        )
        if provider is None or "token" not in provider.auth_modes:
            raise VaultProtocolError("bad_field")
        body = await self._strict_json_body(request)
        if (
            not set(body) <= {"token", "expires_at"}
            or "token" not in body
            or not isinstance(body["token"], str)
        ):
            raise VaultProtocolError("bad_field")
        raw_token = body["token"].strip()
        if not raw_token or is_missing(raw_token):
            raise VaultProtocolError("bad_field")
        expires_raw = body.get("expires_at")
        if expires_raw is not None and not isinstance(expires_raw, str):
            raise VaultProtocolError("bad_field")
        expires_at = None
        if expires_raw:
            try:
                expires_at = datetime.fromisoformat(expires_raw)
            except ValueError:
                raise VaultProtocolError("bad_field") from None
        if not self._credential_attempts.take(token):
            raise VaultProtocolError("rate_limited")
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as probe_http:
            try:
                verified = await verify_static_token(provider, raw_token, probe_http)
            except ProviderError as exc:
                problem = str(exc)
                log.info(
                    "%s token was not accepted: %s",
                    app_key,
                    "the value was not accepted" if raw_token in problem else problem,
                )
                raise VaultProtocolError("bad_field") from None

        async def connect(conn, task: LeaseWork, refs: dict[str, int]) -> dict[str, Any]:
            runtime, http = await self._provider_runtime(request, conn, task, service, refs)
            try:
                connection = await runtime.connect_token(
                    app_key, raw_token, expires_at=expires_at, verified=verified
                )
            except ProviderError:
                raise VaultProtocolError("category_unavailable") from None
            finally:
                await http.aclose()
            return {
                "connected": True,
                "app": app_key,
                "identity": connection.account_label,
            }

        await self._run_credential_write(
            request,
            service,
            token,
            use_case="panel.credential_set",
            label="Connect an app with an access token",
            cred_writes=5,
            op_writes=1,
            work=connect,
            receive=receive,
            send=send,
        )

    async def _panel_write(
        self,
        request: Request,
        service: LeaseService,
        mutation: str,
        token: bytes,
        receive: Receive,
        send: Send,
    ) -> None:
        categories = {
            "memory_forget": ("memory", "operations"),
            "profile_confirm": ("operations", "workspace"),
            "workspace_save": ("operations", "workspace"),
            "approval_decide": ("operations", "workspace"),
        }.get(mutation, ("operations",))
        refs = active_refs(service, categories)
        ver = refs["operations"]
        messages: list[Message] = []

        async def capture(message: Message) -> None:
            messages.append(message)

        try:
            async with service.work(
                operation="panel_write",
                use_case=f"panel.{mutation}",
                refs=refs.items(),
                ttl=_TTL,
                writes=dict.fromkeys(refs.items(), 32),
                grant_wait=_PANEL_GRANT_WAIT,
            ) as task:
                async with task.transaction() as conn:
                    await _require_delivery_session(conn, token, service)
                    tx = TransactionPool(conn)
                    state = request.state
                    state.vault_owner = True
                    state.audit = audit = AuditLog.scoped(tx, task.scope, ver=ver)
                    if mutation.startswith(("contact_", "setting_")):
                        await conn.execute("SELECT pg_advisory_xact_lock(201112159, 10)")
                        state.config, state.config_manager = await _config_manager(
                            tx, task.scope, ver, self.config_path
                        )
                    elif mutation == "personality_set":
                        state.agent_settings = AgentSettings.scoped(tx, task.scope, ver=ver)
                    elif mutation.startswith("alert_"):
                        state.alerts = await self._alert_engine(tx, task, ver)
                    elif mutation == "memory_forget":
                        config = await scoped_config(tx, task.scope, ver, self.config_path)
                        state.memory_control = await _panel_memory(request, tx, task, config, refs)
                    elif mutation == "approval_decide":
                        config = await scoped_config(tx, task.scope, ver, self.config_path)
                        state.agent, _ = local_action_agent(tx, task.scope, refs, config)
                    elif "workspace" in refs:
                        await lock_workspace(conn)
                        config = await scoped_config(tx, task.scope, ver, self.config_path)
                        if not config.workspace.enabled:
                            raise VaultProtocolError("category_unavailable")
                        state.workspace = Workspace.scoped(tx, task.scope, ver=refs["workspace"])
                    elif mutation == "proactive_feedback":
                        config = await scoped_config(tx, task.scope, ver, self.config_path)
                        store = ProactiveStore.scoped(tx, task.scope, audit, ver=ver)
                        state.proactive_worker = ProactiveWorker(
                            store=store,
                            config=config,
                            budget=Budget(DailyCounters(tx), config.proactive),
                            approvals=Approvals.scoped(tx, task.scope, audit, ver=ver),
                        )
                        state.local_proactive_feedback = True
                        state.proactive_store = store
                    await self.app(request.scope, receive, capture)
                    await _require_delivery_session(conn, token, service)
                async with task.transaction() as conn:
                    await _require_delivery_session(conn, token, service)
                    for message in messages:
                        await send(message)
        except* (VaultError, VaultProtocolError, *STORAGE_ERRORS) as exc:
            for error in exc.exceptions:
                if isinstance(error, VaultProtocolError):
                    raise error from None
            raise VaultProtocolError("category_unavailable") from None
        finally:
            request.scope.pop("state", None)

    async def _alert_engine(self, pool, task: LeaseWork, ver: int) -> AlertEngine:
        config = await scoped_config(pool, task.scope, ver, self.config_path)
        return AlertEngine(
            config=config,
            store=AlertStore.scoped(
                pool, task.scope, AuditLog.scoped(pool, task.scope, ver=ver), ver=ver
            ),
            notifications=AlertNotifications.scoped(pool, task.scope, ver=ver),
            timezone=config.memory.default_timezone,
        )

    async def _provider_runtime(
        self,
        request: Request,
        conn,
        task: LeaseWork,
        service: LeaseService,
        refs,
        *,
        owner_session: bytes | None = None,
    ):
        """A provider runtime over this request's fenced transaction.

        Every provider read and write goes through the scoped stores, so a
        lock or an epoch change closes the door mid-flight, and the caller
        commits before the response is sent.
        """
        tx = TransactionPool(conn)
        config = await task.step(
            lambda: scoped_config(tx, task.scope, refs["operations"], self.config_path)
        )
        http = httpx.AsyncClient(follow_redirects=False, trust_env=False)
        store = ProviderStore.scoped(tx, task.scope, ver=refs["credentials"])
        secrets = SecretStore.scoped(tx, task.scope, ver=refs["credentials"])
        resolver = _StoredSecrets(secrets)
        audit = AuditLog.scoped(tx, task.scope, ver=refs["operations"])
        request.state.provider_config = config
        request.state.resolver = resolver
        runtime = ProviderRuntime(
            definitions=list(PROVIDERS),
            store=store,
            oauth=OAuthEngine(
                store=store,
                resolver=resolver,
                http=http,
                audit=audit,
                vault_epoch=service.installation.epoch,
                owner_session_hash=owner_session,
            ),
            http=http,
            registry=ToolRegistry(),
            audit=audit,
            resolver=resolver,
            config=config,
            public_base_url=service.installation.origin or "",
            secrets=secrets,
        )
        return runtime, http

    async def _providers(
        self,
        request: Request,
        service: LeaseService,
        token: bytes,
        receive: Receive,
        send: Send,
        *,
        write: bool,
    ) -> None:
        refs = active_refs(service, ("credentials", "operations"))
        use_case = "provider.panel_write" if write else "provider.panel_read"
        may_update_credentials = write or request.url.path == "/api/providers/drive/files"
        writes = (
            {
                ("credentials", refs["credentials"]): _PROVIDER_WRITES,
                ("operations", refs["operations"]): _PROVIDER_WRITES,
            }
            if may_update_credentials
            else None
        )
        buffered: list[Message] = []

        async def capture(message: Message) -> None:
            buffered.append(message)

        async def run(task: LeaseWork) -> None:
            async with task.transaction() as conn:
                await _require_delivery_session(conn, token, service)
                runtime, http = await self._provider_runtime(
                    request, conn, task, service, refs, owner_session=token
                )
                request.state.vault_owner = True
                request.state.provider_runtime = runtime
                try:
                    await self.app(
                        request.scope, receive, capture if may_update_credentials else send
                    )
                finally:
                    await http.aclose()

        try:
            async with service.work(
                operation="approved_dispatch",
                use_case=use_case,
                refs=refs.items(),
                ttl=_TTL,
                writes=writes,
                grant_wait=_PANEL_GRANT_WAIT,
            ) as task:
                await run(task)
                if buffered:
                    async with task.transaction() as conn:
                        await _require_delivery_session(conn, token, service)
                        for message in buffered:
                            await send(message)
        except* (VaultError, VaultProtocolError, *STORAGE_ERRORS) as exc:
            for error in exc.exceptions:
                if isinstance(error, VaultProtocolError):
                    raise error from None
            raise VaultProtocolError("category_unavailable") from None

    async def _oauth_return(self, scope: Scope, receive: Receive, send: Send) -> None:
        """The provider sign-in return, which carries no panel session."""
        request = Request({**scope, "state": dict(scope.get("state", {}))}, receive)
        route = re.fullmatch(r"/api/oauth/([a-z][a-z0-9_]*)/callback", scope["path"])
        state = request.query_params.get("state", "")
        reject = Response(
            "The sign-in did not finish. Open Apps and start a new sign-in.",
            status_code=400,
            media_type="text/plain",
        )
        if route is None or not re.fullmatch(r"[A-Za-z0-9_-]{43}", state):
            await reject(scope, receive, send)
            return
        provider_key = route.group(1)
        state_hash = sha256(state.encode("ascii")).hexdigest()
        try:
            runtime: VaultRuntime | None = getattr(request.app.state, "vault_runtime", None)
            if runtime is None:
                raise VaultProtocolError("unavailable")
            service = runtime.serving()
            pool = request.app.state.pool
            epoch = service.installation.epoch
            if request.query_params.get("error"):
                mode = await ProviderStore.claim_callback(
                    pool, state_hash, provider_key, epoch, cancelled=True
                )
                response = app_return(connected=False) if mode == "app" else reject
                await response(scope, receive, send)
                return
            code = request.query_params.get("code", "")
            panel_session = await ProviderStore.callback_owner(
                pool, state_hash, provider_key, epoch
            )
            if not code or len(code) > 4096 or panel_session is None:
                await reject(scope, receive, send)
                return
            await _require_delivery_session(pool, panel_session, service)
            permits = runtime.credential_permits
            use_case = "provider.oauth_callback"
            digest = hmac_digest(
                panel_session, canonical_bytes([use_case, provider_key, state_hash, code]), "sha256"
            )
            provider_name = next(
                (provider.name for provider in PROVIDERS if provider.key == provider_key),
                "the connected app",
            )
            permit = await permits.request(
                service,
                session=panel_session,
                digest=digest,
                use_case=use_case,
                label=f"Finish signing in to {provider_name}",
            )
        except VaultProtocolError as exc:
            if exc.code == "credential_confirmation":
                response = Response(
                    "Confirm this sign-in in Android Vault access, then reload this page.",
                    status_code=exc.status,
                    media_type="text/plain",
                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
                )
                await response(scope, receive, send)
                return
            await JSONResponse(
                exc.payload(), status_code=exc.status, headers={"Cache-Control": "no-store"}
            )(scope, receive, send)
            return
        refs = active_refs(service, ("credentials", "operations"))
        buffered: list[Message] = []

        async def capture(message: Message) -> None:
            buffered.append(message)

        async def exchange():
            claimed = False
            try:
                async with service.permitted_work(
                    permit,
                    use_case=use_case,
                    refs=refs.items(),
                    ttl=_TTL,
                    grant_wait=_PANEL_GRANT_WAIT,
                    writes={
                        ("credentials", refs["credentials"]): _PROVIDER_WRITES,
                        ("operations", refs["operations"]): _PROVIDER_WRITES,
                    },
                ) as task:
                    async with task.transaction() as conn:
                        await _require_delivery_session(conn, panel_session, service)
                        if not await ProviderStore.claim_callback(
                            conn, state_hash, provider_key, epoch
                        ):
                            raise VaultProtocolError("conflict")
                        await permits.complete(conn, permit)
                    claimed = True
                    async with task.transaction() as conn:
                        await _require_delivery_session(conn, panel_session, service)
                        provider, http = await self._provider_runtime(
                            request, conn, task, service, refs
                        )
                        request.state.vault_owner = True
                        request.state.provider_runtime = provider
                        try:
                            await self.app(request.scope, receive, capture)
                        finally:
                            await http.aclose()
                    async with task.transaction() as conn:
                        await _require_delivery_session(conn, panel_session, service)
                        for message in buffered:
                            await send(message)
            except* (VaultError, VaultProtocolError, *STORAGE_ERRORS) as exc:
                for error in exc.exceptions:
                    if isinstance(error, VaultProtocolError):
                        raise error from None
                raise VaultProtocolError("category_unavailable") from None
            finally:
                if claimed:
                    await permits.finish(permit)

        try:
            await _run_private(exchange())
        except VaultError:
            await JSONResponse(
                {"code": "category_unavailable"},
                status_code=423,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
            return
        except VaultProtocolError as exc:
            await JSONResponse(
                exc.payload(), status_code=exc.status, headers={"Cache-Control": "no-store"}
            )(scope, receive, send)
            return

    async def _endpoint(
        self,
        request: Request,
        service: LeaseService,
        task: LeaseWork,
        config: AppConfig,
        refs,
        token: bytes,
    ) -> Callable[[Receive, Send], Awaitable[None]]:
        pool = request.app.state.pool
        scope = task.scope
        if request.url.path in {"/v1/models", "/api/settings/models"}:
            # the models this instance can actually reach: each stored key is
            # asked for its own list, exactly as the credential rows read them,
            # so a key pasted a moment ago fills the pickers. A provider that
            # doesn't answer is left out with its own plain note, never as a
            # dead group. This is why the read carries the credential scope.
            catalog = ModelCatalog(request.state.resolver)
            refresh = "refresh" in request.query_params

            async def models(receive: Receive, send: Send) -> None:
                feed = await catalog.feed(refresh=refresh)
                if request.url.path == "/v1/models":
                    payload: dict = {
                        "object": "list",
                        "data": [
                            {"id": model, "object": "model", "owned_by": group["provider"]}
                            for group in feed["providers"]
                            for model in group["models"]
                        ],
                    }
                else:
                    payload = feed
                await JSONResponse(payload)(request.scope, receive, send)

            return models
        if request.url.path == "/api/memory/search":

            async def search(receive: Receive, send: Send) -> None:
                try:
                    body = await request.json()
                except (ValueError, UnicodeError):
                    raise VaultProtocolError("malformed") from None
                if not isinstance(body, dict) or not isinstance(body.get("query"), str):
                    raise VaultProtocolError("bad_field")
                result = await memory_search(service, pool, task, config, body["query"], token)
                await JSONResponse({"result": result})(request.scope, receive, send)

            return search
        if request.url.path == "/api/events":
            request.state.events = EventStore.scoped(
                pool, scope, None, config.contacts, ver=refs["memory"]
            )
        if request.url.path == "/api/audit":
            request.state.audit = AuditLog.scoped(pool, scope, ver=refs["operations"])
        if request.url.path == "/api/approvals":
            ver = refs["operations"]
            request.state.approvals = Approvals.scoped(
                pool, scope, AuditLog.scoped(pool, scope, ver=ver), ver=ver
            )
        if request.url.path == "/api/tasks":
            ver = refs["operations"]
            request.state.scheduler = Scheduler.scoped(
                pool, scope, AuditLog.scoped(pool, scope, ver=ver), ver=ver
            )
        if request.url.path == "/api/traces" or request.url.path.startswith("/api/traces/"):
            request.state.traces = Traces.scoped(pool, scope, ver=refs["operations"])
        if request.url.path == "/api/proactive/tasks":
            ver = refs["operations"]
            request.state.local_proactive_feedback = True
            request.state.proactive_store = ProactiveStore.scoped(
                pool, scope, AuditLog.scoped(pool, scope, ver=ver), ver=ver
            )
        if request.url.path == "/api/settings/personality":
            request.state.agent_settings = AgentSettings.scoped(pool, scope, ver=refs["operations"])
        if request.url.path == "/api/alerts":
            ver = refs["operations"]
            request.state.alerts_store = alerts = AlertStore.scoped(
                pool, scope, AuditLog.scoped(pool, scope, ver=ver), ver=ver
            )
            request.state.alerts = AlertEngine(
                config=config,
                store=alerts,
                notifications=AlertNotifications.scoped(pool, scope, ver=ver),
                timezone=config.memory.default_timezone,
            )
        if request.url.path == "/api/memory":
            request.state.entities = Entities.scoped(pool, scope, None, None, ver=refs["memory"])
        if request.url.path in {"/api/memory/items", "/api/memory/overview", "/api/memory/claims"}:
            request.state.memory_control = await _panel_memory(request, pool, task, config, refs)
        if "workspace" in refs and config.workspace.enabled:
            request.state.workspace = Workspace.scoped(pool, scope, ver=refs["workspace"])
        if "media" in refs:
            request.state.media_store = MediaStore.scoped(
                pool, scope, config.media, ver=refs["media"]
            )
        return lambda receive, send: self.app(request.scope, receive, send)


class ShellCors:
    """CORS for the packaged shell's fixed local origin and nothing else.

    A browser page served from the shell origin calls the paired server with a
    bearer, so it needs an explicit allowlist and a preflight answer. The
    shell receives no credentialed CORS headers.
    """

    _PREFLIGHT = {
        "Access-Control-Allow-Origin": SHELL_ORIGIN,
        "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "authorization, content-type, if-none-match, idempotency-key",
        "Access-Control-Max-Age": "0",
        "Cache-Control": "no-store",
        "Vary": "Origin, Access-Control-Request-Method",
    }

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        origin = next(
            (
                value.decode("latin-1")
                for key, value in scope.get("headers", ())
                if key == b"origin"
            ),
            None,
        )
        if origin != SHELL_ORIGIN:
            await self.app(scope, receive, send)
            return
        if scope["method"] == "OPTIONS":
            headers = self._PREFLIGHT
            if Headers(scope=scope).get("access-control-request-method") == "GET":
                headers = {
                    **headers,
                    "Access-Control-Allow-Methods": "GET",
                    "Access-Control-Max-Age": "300",
                }
            await Response(status_code=204, headers=headers)(scope, receive, send)
            return

        async def send_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (key, value)
                    for key, value in message["headers"]
                    if key not in {b"access-control-allow-origin", b"vary"}
                ] + [
                    (b"access-control-allow-origin", SHELL_ORIGIN.encode("ascii")),
                    (
                        b"access-control-expose-headers",
                        b"etag, x-aether-vault-epoch, x-aether-vault-access, x-aether-page-resume, server-timing",
                    ),
                    (b"vary", b"Origin"),
                ]
            await send(message)

        await self.app(scope, receive, send_cors)
