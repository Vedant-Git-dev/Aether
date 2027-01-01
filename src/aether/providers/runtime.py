"""The provider runtime: one place that owns connections, tools, and polls."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from ..authz.audit import AuditLog
from ..config import AppConfig
from ..connectors.polling import next_poll_delay
from ..connectors.registry import ToolRegistry, provider_capability
from ..llm.types import WireSpec
from ..message_catalog import render as render_message
from ..origin import current_origin
from ..secret_env import EnvResolver
from ..secret_store import SecretStore
from ..tools.model import ToolBehavior
from ..tools.result import ToolOutcome
from .oauth import OAuthEngine
from .scopes import describe_many
from .store import ProviderStore
from .types import (
    AppDefinition,
    ConnectResult,
    PollResult,
    ProviderAppView,
    ProviderAuthError,
    ProviderConnection,
    ProviderCryptoError,
    ProviderDefinition,
    ProviderError,
    ProviderHTTPError,
    ProviderNotConfigured,
    ProviderRateLimited,
    ProviderReauthRequired,
    ToolDefinition,
)

log = logging.getLogger("aether.providers")

_REFRESH_WINDOW = timedelta(seconds=60)
_RETRY_AFTER_CAP_SECONDS = 2.0


_WRITE_RECEIPTS = {
    "send_email": ("id",),
    "create_draft": ("id",),
    "send_draft": ("id",),
    "create_post": ("id",),
    "create_issue": ("issue", "number"),
    "comment_on_issue": ("comment", "id"),
    "comment_on_pull_request": ("comment", "id"),
    "create_event": ("event", "id"),
    "update_event": ("event", "id"),
    "create_folder": ("folder", "id"),
    "create_document": ("document", "id"),
    "append_text": ("document_id",),
}


def _binding(connection: ProviderConnection) -> dict[str, Any]:
    return {
        "provider": connection.provider,
        "app": connection.app,
        "mode": connection.auth_mode,
        "account": connection.account_id,
        "label": connection.account_label,
        "scopes": sorted(connection.scopes.split()),
        "key": connection.key_id,
        "created": str(connection.created_at),
        "updated": str(connection.updated_at),
    }


def _mail_account(connection):
    return str(connection.account_id or connection.account_label or connection.created_at)


class ProviderContext:
    """What a provider tool handler gets: the connection and safe HTTP."""

    def __init__(
        self,
        runtime: ProviderRuntime,
        provider: ProviderDefinition,
        app: AppDefinition,
        connection: ProviderConnection,
    ) -> None:
        self._runtime = runtime
        self.provider = provider
        self.app = app
        self.connection = connection
        self.effect = None
        self.write_response_received = False
        self.target = {}
        # cursor values a poll earns but must not commit before the caller
        # has durably ingested the payload; the runtime owns the commit
        self._pending: dict[str, str] = {}
        self.mail_files = {}

    def stage_sync(self, key: str, value: str) -> None:
        self._pending[key] = value

    @property
    def pending(self) -> dict[str, str]:
        return dict(self._pending)

    @property
    def app_settings(self) -> Any:
        """This app's own knobs from the live config, or None."""
        return getattr(self._runtime._config.providers, self.app.key, None)

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        base = self.app.api_base or self.provider.api_base
        url = path if path.startswith(("http://", "https://")) else f"{base}{path}"
        response = await self._runtime.request(
            self.connection, method, url, effect=self.effect, **kwargs
        )
        if method.upper() not in ("GET", "HEAD"):
            self.write_response_received = True
        return response

    async def json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self.request(method, path, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderHTTPError(
                502, f"{self.provider.name} returned an unreadable answer"
            ) from exc

    async def get_sync(self, key: str) -> str | None:
        return await self._runtime.get_sync(self.provider.key, self.app.key, key)

    async def set_sync(self, key: str, value: str) -> None:
        await self._runtime.set_sync(self.provider.key, self.app.key, key, value)


class ProviderRuntime:
    def __init__(
        self,
        *,
        definitions: list[ProviderDefinition],
        store: ProviderStore | None,
        oauth: OAuthEngine | None,
        http: httpx.AsyncClient,
        registry: ToolRegistry,
        audit: AuditLog,
        resolver: EnvResolver,
        config: AppConfig,
        public_base_url: str,
        port: int = 8000,
        secrets: SecretStore | None = None,
        approvals: Any = None,
    ) -> None:
        self._definitions = {provider.key: provider for provider in definitions}
        self._store = store
        self._oauth = oauth
        self._http = http
        self._registry = registry
        self._audit = audit
        self._resolver = resolver
        self._secrets = secrets
        self._approvals = approvals
        self._config = config
        self._public_base_url = public_base_url.rstrip("/")
        self._port = port
        self._locks: dict[str, asyncio.Lock] = {}
        self._apps: dict[str, tuple[ProviderDefinition, AppDefinition]] = {}
        for provider in definitions:
            for app in provider.apps:
                self._apps[app.key] = (provider, app)
        # one process does every write, so every poll's cursor and state is
        # safe to keep here: the database is read once per key and written
        # only when the value actually changes. A restart reloads lazily.
        self._connections: dict[str, ProviderConnection] | None = None
        self._sync_values: dict[tuple[str, str, str], str | None] = {}

    def invalidate_connections(self) -> None:
        """The next poll or tool registration reloads the connection rows."""
        self._connections = None

    async def _connection_map(self, *, refresh: bool = False) -> dict[str, ProviderConnection]:
        assert self._store is not None
        if refresh or self._connections is None:
            self._connections = {conn.provider: conn for conn in await self._store.list()}
        return self._connections

    # -- registration -------------------------------------------------------

    async def register_tools(self) -> int:
        if self._store is None or not self._config.providers.enabled:
            self._registry.drop_provider_tools()
            return 0
        try:
            connections = await self._connection_map(refresh=True)
        except Exception:
            log.exception("could not load provider connections")
            connections = {}
        self._registry.drop_provider_tools()
        added = 0
        for _app_key, (provider, app) in self._apps.items():
            connection = connections.get(provider.key)
            if connection is None or connection.status != "active":
                continue
            for tool in self._available_tools(connection, app):
                spec = WireSpec(
                    name=f"{app.key}__{tool.key}",
                    description=tool.description,
                    input_schema=tool.input_schema,
                    source=app.key,
                )

                async def prepare(ready, validate=tool.validate):
                    validate(ready.arguments)

                self._registry.add_provider(
                    spec,
                    self._handler(provider, app, tool, connection),
                    effect=tool.effect,
                    behavior=ToolBehavior("live", background=True)
                    if tool.background_read
                    else None,
                    review=self._reviewer(provider, app, tool, connection),
                    prepare=prepare if tool.validate else None,
                    source=app.key,
                    auth_mode=connection.auth_mode,
                    required_scopes=tool.required_scopes,
                    account=connection.account_id or connection.account_label,
                    revision=tool.revision or tool.handler.__qualname__,
                )
                added += 1
        return added

    def _reviewer(self, provider, app, tool, registered):
        account = registered.account_id or registered.account_label

        async def review(params):
            connection = await self._connection(provider.key)
            if (
                connection.account_id or connection.account_label
            ) != account or tool not in self._available_tools(connection, app):
                raise ProviderError(
                    "The account or permissions changed. Please request a new review."
                )
            ctx = ProviderContext(self, provider, app, connection)
            target = await tool.review(ctx, params) if tool.review else {}
            return {"connection": _binding(connection), "target": target}

        return review

    def _handler(
        self,
        provider: ProviderDefinition,
        app: AppDefinition,
        tool: ToolDefinition,
        registered: ProviderConnection,
    ):
        account = registered.account_id or registered.account_label
        mode = registered.auth_mode

        async def handler(params: dict[str, Any]) -> Any:
            connection = await self._connection(provider.key)
            if (
                (connection.account_id or connection.account_label) != account
                or connection.auth_mode != mode
                or tool not in self._available_tools(connection, app)
            ):
                raise ProviderError(
                    "The connected account or permissions changed. Please request the action again."
                )
            ctx = ProviderContext(self, provider, app, connection)
            ctx.effect = tool.effect
            review = current_origin().reference.get("provider")
            if review:
                if review["connection"] != _binding(connection):
                    raise ProviderError("The connection changed. Please request a new review.")
                ctx.target = review["target"]
            elif tool.review:
                raise ProviderError("This action needs a current review.")
            try:
                raw = await tool.handler(ctx, params)
            except ProviderHTTPError as exc:
                if exc.status == 412 or (exc.status == 400 and ctx.target):
                    return ToolOutcome.refused(
                        "The service rejected the reviewed change. Please request a new review."
                    )
                if tool.effect != "read" and exc.status not in (400, 401, 403, 404, 409, 422, 429):
                    return ToolOutcome.uncertain()
                return ToolOutcome(
                    "error", exc.plain, code="transient" if exc.status >= 500 else "rejected"
                )
            except ProviderError:
                raise
            except Exception:
                return (
                    ToolOutcome.error("The lookup failed.")
                    if tool.effect == "read"
                    else ToolOutcome.uncertain()
                )
            outcome = tool.outcome(raw)
            if (
                tool.effect != "read"
                and ctx.write_response_received
                and not isinstance(raw, ToolOutcome)
                and outcome.is_error
            ):
                return ToolOutcome.uncertain()
            if tool.effect == "read" or outcome.is_error or isinstance(raw, ToolOutcome):
                return outcome
            data = (
                raw.get("data") if isinstance(raw, dict) and raw.get("successful") is True else None
            )
            if not isinstance(data, dict):
                return ToolOutcome.uncertain()
            ref = data
            for field in _WRITE_RECEIPTS.get(tool.key, ()):
                ref = ref.get(field) if isinstance(ref, dict) else None
            if not ((type(ref) is int and ref > 0) or (isinstance(ref, str) and ref.strip())):
                return ToolOutcome.uncertain()
            if tool.key == "update_event" and ref != params.get("event_id"):
                return ToolOutcome.uncertain()
            return ToolOutcome.confirmed(outcome.message, kind=tool.key, ref=ref)

        return handler

    def _available_tools(self, connection: ProviderConnection, app: AppDefinition):
        if app.key in connection.disabled_apps:
            return
        scopes = set(connection.scopes.split()) if connection.scopes else set()
        for tool in app.tools:
            if connection.auth_mode not in tool.available_in:
                continue
            if tool.required_scopes and not set(tool.required_scopes).issubset(scopes):
                continue
            yield tool

    # -- connection views ---------------------------------------------------

    async def feed(self) -> dict[str, Any]:
        configured = (
            self._store is not None and self._oauth is not None and self._config.providers.enabled
        )
        connections: dict[str, ProviderConnection] = {}
        if self._store is not None:
            try:
                connections = {conn.provider: conn for conn in await self._store.list()}
            except Exception:
                log.exception("could not read provider connections")
        providers: list[dict[str, Any]] = []
        apps: list[ProviderAppView] = []
        for provider in self._definitions.values():
            client_configured = False
            if self._oauth is not None:
                client_configured = await self._oauth.client_configured(provider)
            providers.append(
                {
                    "key": provider.key,
                    "name": provider.name,
                    "configured": client_configured,
                    "auth_modes": list(provider.auth_modes),
                    "default_auth_mode": provider.default_auth_mode,
                    "setup_url": provider.setup_url,
                    "setup_steps": list(provider.setup_steps),
                    "redirect_uri": self.redirect_uri(provider),
                    "client_id_name": provider.client_id_name or "",
                    "client_secret_name": provider.client_secret_name or "",
                }
            )
            for app in provider.apps:
                connection = connections.get(provider.key)
                if connection and app.key in connection.disabled_apps:
                    connection = None
                available = 0
                if connection is not None and connection.status == "active":
                    available = sum(1 for _ in self._available_tools(connection, app))
                setup_required = not configured or (
                    provider.default_auth_mode == "oauth" and not client_configured
                )
                requested_scopes, granted_scopes, missing_scopes = self._scope_audit(
                    provider, app, connection
                )
                apps.append(
                    ProviderAppView(
                        key=app.key,
                        name=app.name,
                        provider=provider.key,
                        connected=connection is not None,
                        status=connection.status if connection is not None else "not_connected",
                        identity=connection.account_label if connection is not None else "",
                        auth_mode=connection.auth_mode
                        if connection is not None
                        else provider.default_auth_mode,
                        scopes=tuple(connection.scopes.split())
                        if connection is not None and connection.scopes
                        else app.scopes,
                        actions=available,
                        setup_required=setup_required,
                        setup_url=provider.setup_url,
                        setup_steps=provider.setup_steps,
                        redirect_uri=self.redirect_uri(provider),
                        last_error=connection.last_error if connection is not None else "",
                        auth_modes=provider.auth_modes,
                        default_auth_mode=provider.default_auth_mode,
                        token_label=provider.static_token.token_label
                        if provider.static_token is not None
                        else "",
                        token_steps=provider.static_token.instructions
                        if provider.static_token is not None
                        else (),
                        token_expires=(
                            provider.static_token.expires
                            if provider.static_token is not None
                            else False
                        ),
                        token_url=(
                            provider.static_token.token_url
                            if provider.static_token is not None
                            else ""
                        ),
                        note=app.note,
                        poll_note=(
                            await self._poll_note(provider.key, app)
                            if connection is not None and connection.status == "active"
                            else ""
                        ),
                        poll_failing=connection is not None
                        and await self._poll_failing(provider.key, app),
                        requested_scopes=requested_scopes,
                        granted_scopes=granted_scopes,
                        missing_scopes=missing_scopes,
                        scope_note=(
                            render_message(
                                "providers.scope_missing",
                                locale=self._config.agent.locale,
                                scopes=describe_many(missing_scopes),
                            )
                            if missing_scopes
                            else ""
                        ),
                    )
                )
        return {
            "configured": configured,
            "apps": [app.__dict__ for app in apps],
            "providers": providers,
        }

    async def connect(self, app_key: str, *, auth_mode: str | None = None) -> ConnectResult:
        provider, app = self._app(app_key)
        if self._store is None or self._oauth is None or not self._config.providers.enabled:
            raise ProviderNotConfigured("provider connections are disabled")
        mode = auth_mode or provider.default_auth_mode
        if mode not in provider.auth_modes:
            raise ProviderAuthError(f"{provider.name} doesn't support that sign-in")
        if mode == "token":
            setup = provider.static_token
            return ConnectResult(
                app=app.key,
                provider=provider.key,
                token_required=True,
                setup_url=(
                    setup.token_url if setup is not None and setup.token_url else provider.setup_url
                ),
                setup_steps=setup.instructions if setup else provider.setup_steps,
            )
        if not await self._oauth.client_configured(provider):
            return ConnectResult(
                app=app.key,
                provider=provider.key,
                setup_required=True,
                setup_url=provider.setup_url,
                setup_steps=provider.setup_steps,
                redirect_uri=self.redirect_uri(provider),
                client_id_name=provider.client_id_name or "",
                client_secret_name=provider.client_secret_name or "",
            )
        async with self._locks.setdefault(f"apps:{provider.key}", asyncio.Lock()):
            existing = await self._connection_or_none(provider.key)
            if (
                existing
                and existing.status == "active"
                and existing.auth_mode == "oauth"
                and app.key in existing.disabled_apps
                and set(app.scopes).issubset(existing.scopes.split())
            ):
                await self._store.set_disabled_apps(
                    provider.key, tuple(key for key in existing.disabled_apps if key != app.key)
                )
                await self.register_tools()
                await self._audit.append(
                    actor="owner",
                    tool_name=f"{app.key}__connect",
                    decision="allow",
                    rules_matched="builtin:owner-connect",
                    params={"provider": provider.key, "app": app.key},
                    outcome=f"{app.name} connected",
                )
                return ConnectResult(app=app.key, provider=provider.key, already_connected=True)
        existing_scopes = (
            tuple(existing.scopes.split())
            if existing is not None and existing.auth_mode == "oauth" and existing.scopes
            else ()
        )
        prompt_consent = (
            existing is None
            or existing.auth_mode != "oauth"
            or existing.status != "active"
            or not set(app.scopes).issubset(set(existing_scopes))
        )
        url = await self._oauth.authorization_url(
            provider,
            app,
            redirect_uri=self.redirect_uri(provider),
            existing_scopes=existing_scopes,
            prompt_consent=prompt_consent,
        )
        return ConnectResult(
            app=app.key,
            provider=provider.key,
            redirect_url=url,
            redirect_uri=self.redirect_uri(provider),
            already_connected=(
                existing is not None
                and existing.auth_mode == "oauth"
                and existing.status == "active"
                and app.key not in existing.disabled_apps
            ),
        )

    async def save_client(
        self, provider_key: str, client_id: str, client_secret: str
    ) -> dict[str, Any]:
        """Write-only OAuth client setup. The values go to the encrypted
        secret store; the reply names what was stored, never the values."""
        provider = self._provider(provider_key)
        if not provider.client_id_name or not provider.client_secret_name:
            raise ProviderNotConfigured(f"{provider.name} doesn't use an OAuth client")
        if self._secrets is None:
            raise ProviderNotConfigured("the secret store isn't wired")
        client_id = client_id.strip()
        client_secret = client_secret.strip()
        if not client_id or not client_secret:
            raise ProviderAuthError("both the client ID and client secret are needed")
        await self._secrets.set(provider.client_id_name, client_id)
        await self._secrets.set(provider.client_secret_name, client_secret)
        await self._audit.append(
            actor="owner",
            tool_name=f"{provider.key}__client_setup",
            decision="allow",
            rules_matched="builtin:owner-setup",
            params={
                "provider": provider.key,
                "client_id_name": provider.client_id_name,
                "client_secret_name": provider.client_secret_name,
            },
            outcome="OAuth client credentials stored encrypted — values never recorded",
        )
        return await self.setup_recipe(provider_key)

    async def picker_recipe(self, provider_key: str) -> dict[str, Any]:
        """The public values the browser needs to open a provider's file
        picker. The client secret and access token never appear here."""
        provider = self._provider(provider_key)
        if not provider.picker_api_key_name or not provider.picker_app_id_name:
            raise ProviderNotConfigured(f"{provider.name} doesn't use a file picker")
        client_id = ""
        if self._oauth is not None:
            client = await self._oauth.client(provider)
            if client is not None:
                client_id = client[0]
        api_key = await self._resolver.resolve(provider.picker_api_key_name) or ""
        app_id = await self._resolver.resolve(provider.picker_app_id_name) or ""
        return {
            "provider": provider.key,
            "configured": bool(client_id and api_key and app_id),
            "client_id": client_id,
            "api_key": api_key,
            "app_id": app_id,
            "scope": provider.picker_scope,
            "origin": self._public_base_url,
            "setup_url": provider.setup_url,
        }

    async def save_picker(self, provider_key: str, api_key: str, app_id: str) -> dict[str, Any]:
        """Write-only file-picker setup. The API key and project number are
        public browser values, but they are stored encrypted like every other
        setup value and the reply never echoes them."""
        provider = self._provider(provider_key)
        if not provider.picker_api_key_name or not provider.picker_app_id_name:
            raise ProviderNotConfigured(f"{provider.name} doesn't use a file picker")
        if self._secrets is None:
            raise ProviderNotConfigured("the secret store isn't wired")
        api_key = api_key.strip()
        app_id = app_id.strip()
        if not api_key or not app_id:
            raise ProviderAuthError("the API key and project number are both needed")
        await self._secrets.set(provider.picker_api_key_name, api_key)
        await self._secrets.set(provider.picker_app_id_name, app_id)
        await self._audit.append(
            actor="owner",
            tool_name=f"{provider.key}__picker_setup",
            decision="allow",
            rules_matched="builtin:owner-setup",
            params={
                "provider": provider.key,
                "api_key_name": provider.picker_api_key_name,
                "app_id_name": provider.picker_app_id_name,
            },
            outcome="file picker setup stored encrypted — values never recorded",
        )
        return await self.picker_recipe(provider_key)

    async def record_picker_selection(
        self, app_key: str, files: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Verify files selected in the browser picker against the connected
        account, then remember them. The picker grant is what lets the
        backend read files it did not create."""
        provider, app = self._app(app_key)
        if app.key != "drive" or not provider.picker_scope:
            raise ProviderAuthError("file picking is only available for Drive")
        connection = await self._connection(provider.key)
        scopes = set(connection.scopes.split()) if connection.scopes else set()
        if app.key in connection.disabled_apps or not set(app.scopes).issubset(scopes):
            raise ProviderAuthError("Drive needs to be connected before files can be picked")
        ctx = ProviderContext(self, provider, app, connection)
        picked: list[dict[str, Any]] = []
        for item in files[:25]:
            if not isinstance(item, dict):
                continue
            file_id = str(item.get("id") or "").strip()
            if not file_id:
                continue
            try:
                data = await ctx.json(
                    "GET",
                    f"/files/{quote(file_id, safe='')}",
                    params={
                        "fields": (
                            "id,name,mimeType,modifiedTime,webViewLink,"
                            "owners(emailAddress,displayName)"
                        )
                    },
                )
            except ProviderHTTPError as exc:
                raise ProviderAuthError(
                    "that file isn't available to Aether — choose it again in the picker"
                ) from exc
            picked.append(
                {
                    "id": str(data.get("id", file_id)),
                    "name": str(data.get("name", item.get("name", ""))),
                    "mime_type": str(data.get("mimeType", item.get("mime_type", ""))),
                    "modified_time": str(data.get("modifiedTime", "")),
                    "web_view_link": str(data.get("webViewLink", "")),
                }
            )
        if not picked:
            raise ProviderAuthError("choose at least one file")
        existing: list[dict[str, Any]] = []
        raw = await ctx.get_sync("picker:selected")
        if raw:
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                parsed = []
            if isinstance(parsed, list):
                existing = [entry for entry in parsed if isinstance(entry, dict)]
        by_id = {str(entry.get("id", "")): entry for entry in existing if entry.get("id")}
        for entry in picked:
            by_id[entry["id"]] = entry
        selected = list(by_id.values())[-50:]
        await ctx.set_sync("picker:selected", json.dumps(selected, ensure_ascii=False))
        await self._audit.append(
            actor="owner",
            tool_name=f"{app.key}__picker",
            decision="allow",
            rules_matched="builtin:file-picker",
            params={"app": app.key, "count": len(picked)},
            outcome=f"selected {len(picked)} file{'' if len(picked) == 1 else 's'} for {app.name}",
        )
        return {"selected": picked, "count": len(selected)}

    async def handle_callback(
        self, provider_key: str, *, code: str, state: str
    ) -> ProviderConnection:
        provider = self._provider(provider_key)
        if self._store is None or self._oauth is None or not self._config.providers.enabled:
            raise ProviderNotConfigured("provider connections are disabled")
        async with self._locks.setdefault(f"apps:{provider.key}", asyncio.Lock()):
            connection = await self._oauth.exchange(provider, code=code, state=state)
        await self.register_tools()
        return connection

    async def connect_token(
        self,
        app_key: str,
        token: str,
        *,
        expires_at: datetime | None = None,
    ) -> ProviderConnection:
        provider, app = self._app(app_key)
        if self._store is None or self._oauth is None or not self._config.providers.enabled:
            raise ProviderNotConfigured("provider connections are disabled")
        if "token" not in provider.auth_modes:
            raise ProviderAuthError(f"{provider.name} only supports browser sign-in")
        token = token.strip()
        if not token:
            raise ProviderAuthError("paste a token first")
        setup = provider.static_token
        if setup and setup.token_prefix and not token.startswith(setup.token_prefix):
            raise ProviderAuthError(
                f"that isn't a {setup.token_label} — it should start with {setup.token_prefix}"
            )
        account_id, label = await self._oauth.identity(provider, token)
        if provider.validate_token is not None:
            await provider.validate_token(self._http, token)
        existing = await self._connection_or_none(provider.key)
        if existing is not None:
            if existing.auth_mode == "oauth":
                await self._oauth.revoke(provider, existing.access_token)
                if existing.refresh_token:
                    await self._oauth.revoke(provider, existing.refresh_token)
            await self._store.delete(provider.key)
        permissions = list(setup.permissions) if setup is not None else []
        connection = ProviderConnection(
            provider=provider.key,
            auth_mode="token",
            account_label=label,
            account_id=account_id,
            app=app.key,
            disabled_apps=tuple(key for key in existing.disabled_apps if key != app.key)
            if existing
            else (),
            access_token=token,
            scopes="; ".join(permissions),
            expires_at=expires_at,
            status="active",
            last_refreshed_at=datetime.now(UTC),
        )
        await self._store.upsert(connection)
        await self._audit.append(
            actor="owner",
            tool_name=f"{app.key}__connect",
            decision="allow",
            rules_matched="builtin:token-consent",
            params={
                "provider": provider.key,
                "app": app.key,
                "auth_mode": "token",
                "permissions": permissions,
            },
            outcome=f"{provider.name} connected",
        )
        await self.register_tools()
        return connection

    async def disconnect(self, app_key: str) -> None:
        provider, app = self._app(app_key)
        if self._store is None or self._oauth is None or not self._config.providers.enabled:
            raise ProviderNotConfigured("provider connections are disabled")
        async with self._locks.setdefault(f"apps:{provider.key}", asyncio.Lock()):
            connection = await self._connection_or_none(provider.key)
            if connection is None or app.key in connection.disabled_apps:
                return
            remaining = any(
                other.key != app.key
                and other.key not in connection.disabled_apps
                and (not other.tools or any(self._available_tools(connection, other)))
                for other in provider.apps
            )
            if remaining:
                await self._store.set_disabled_apps(
                    provider.key, (*connection.disabled_apps, app.key)
                )
            else:
                if connection.auth_mode == "oauth":
                    await self._oauth.revoke(provider, connection.access_token)
                    if connection.refresh_token:
                        await self._oauth.revoke(provider, connection.refresh_token)
                await self._store.delete(provider.key)
                self._sync_values = {
                    key: value for key, value in self._sync_values.items() if key[0] != provider.key
                }
            await self.register_tools()
            for affected in (app,) if remaining else provider.apps:
                await self._fail_pending(
                    affected.key, f"{affected.key} was disconnected — the held action did not run"
                )
        await self._audit.append(
            actor="owner",
            tool_name=f"{app.key}__disconnect",
            decision="allow",
            rules_matched="builtin:owner-disconnect",
            params={"provider": provider.key, "app": app.key},
            outcome=f"{app.name} disconnected",
        )

    async def get_sync(self, provider: str, app: str, key: str) -> str | None:
        if self._store is None:
            return None
        cache_key = (provider, app, key)
        if cache_key in self._sync_values:
            return self._sync_values[cache_key]
        value = await self._store.get_sync(provider, app, key)
        self._sync_values[cache_key] = value
        return value

    async def set_sync(self, provider: str, app: str, key: str, value: str) -> None:
        if self._store is None:
            return
        cache_key = (provider, app, key)
        if cache_key in self._sync_values and self._sync_values[cache_key] == value:
            return
        await self._store.set_sync(provider, app, key, value)
        self._sync_values[cache_key] = value

    # -- polling ------------------------------------------------------------

    async def mail_account(self):
        connection = await self._connection_or_none("google")
        if connection and connection.status == "active" and "gmail" not in connection.disabled_apps:
            return _mail_account(connection)
        return ""

    async def poll_due(self, now: datetime | None = None) -> list[PollResult]:
        if self._store is None or self._oauth is None or not self._config.providers.enabled:
            return []
        now = now or datetime.now(UTC)
        try:
            connections = await self._connection_map()
        except Exception:
            log.exception("could not read provider connections for polling")
            return []
        results: list[PollResult] = []
        for provider in self._definitions.values():
            connection = connections.get(provider.key)
            if connection is None or connection.status != "active":
                continue
            for app in provider.apps:
                if app.key in connection.disabled_apps:
                    continue
                for poll in app.polls:
                    lock = self._locks.setdefault(f"poll:{app.key}:{poll.key}", asyncio.Lock())
                    async with lock:
                        interval = self._poll_interval(app, poll)
                        if interval <= 0:
                            continue
                        failures_raw = await self.get_sync(
                            provider.key, app.key, f"poll:{poll.key}:failures"
                        )
                        try:
                            failures = max(0, int(failures_raw or 0))
                        except (TypeError, ValueError):
                            failures = 0
                        delay = next_poll_delay(
                            interval,
                            failures=failures,
                            jitter=self._config.proactive.poll_jitter,
                        )
                        last_raw = await self.get_sync(
                            provider.key, app.key, f"poll:{poll.key}:last"
                        )
                        last = _parse_time(last_raw)
                        if last is not None and now < last + timedelta(minutes=delay):
                            continue
                        ctx = ProviderContext(self, provider, app, connection)
                        try:
                            payload = await poll.handler(ctx)
                        except ProviderError as exc:
                            log.warning("provider poll failed for %s: %s", app.key, exc)
                            await self._set_poll_state(
                                provider.key,
                                app.key,
                                poll.key,
                                now,
                                failures + 1,
                                error=exc.plain,
                            )
                            continue
                        await self._set_poll_state(provider.key, app.key, poll.key, now, 0)
                        if payload:
                            results.append(
                                PollResult(
                                    app=app.key,
                                    tool=f"{app.key}__{poll.key}",
                                    payload=payload,
                                    poll_key=poll.key,
                                    cursor=ctx.pending,
                                    mail_files=ctx.mail_files,
                                    mail_account=_mail_account(connection)
                                    if app.key == "gmail"
                                    else "",
                                )
                            )
                        elif ctx.pending:
                            # nothing to deliver: the cursor can move now
                            await self._commit_cursor(provider.key, app.key, ctx.pending)
        return results

    async def commit_poll(self, result: PollResult) -> None:
        """Move a poll's cursor after its payload is durably ingested.

        A crash between the poll and the ingest leaves the cursor where it
        was, so the next run re-reads the same window. Ingest dedups by the
        provider's own message id, so the repeat is invisible.
        """
        if self._store is None or not result.poll_key or not result.cursor:
            return
        found = self._apps.get(result.app)
        if found is None:
            return
        provider, _ = found
        await self._commit_cursor(provider.key, result.app, result.cursor)

    async def _commit_cursor(self, provider: str, app: str, cursor: dict[str, str]) -> None:
        for key, value in cursor.items():
            await self.set_sync(provider, app, key, value)

    async def _set_poll_state(
        self,
        provider: str,
        app: str,
        key: str,
        now: datetime,
        failures: int,
        *,
        error: str = "",
    ) -> None:
        """One poll's facts — when it last ran and whether it is failing.

        Values are sealed in the sync store. `last_error` carries the plain
        sentence a provider gave, never a raw response body. The in-memory
        sync cache means an unchanged value is not written again; `last`
        changes on every run, so it is the one write a healthy poll owes.
        """
        assert self._store is not None
        previous = 0
        raw = await self.get_sync(provider, app, f"poll:{key}:failures")
        try:
            previous = max(0, int(raw or 0))
        except (TypeError, ValueError):
            previous = 0
        # `last` is the schedule, not content: it lives in memory so a
        # healthy poll that found nothing writes nothing at all. A restart
        # simply polls once immediately, which ingest dedups.
        self._sync_values[(provider, app, f"poll:{key}:last")] = now.isoformat()
        await self.set_sync(provider, app, f"poll:{key}:failures", str(max(0, failures)))
        if failures == 0:
            last_ok = await self.get_sync(provider, app, f"poll:{key}:last_ok")
            if previous > 0 or not last_ok:
                await self.set_sync(provider, app, f"poll:{key}:last_ok", now.isoformat())
        elif error:
            last_error = await self.get_sync(provider, app, f"poll:{key}:last_error")
            if last_error != error:
                await self.set_sync(provider, app, f"poll:{key}:last_error", error)

    @staticmethod
    def _scope_audit(
        provider: ProviderDefinition,
        app: AppDefinition,
        connection: ProviderConnection | None,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Requested vs granted, with the gap the app card explains.

        A token connection reports no scopes at all, and an OAuth row
        written before scopes were recorded is empty too; neither is a
        missing grant, so both read as "unknown" and produce no warning.
        """
        requested = tuple(dict.fromkeys((*app.scopes, *provider.base_scopes)))
        if connection is None or connection.auth_mode != "oauth" or not connection.scopes:
            return requested, (), ()
        granted = tuple(dict.fromkeys(connection.scopes.split()))
        effective = set(granted)
        if provider.key == "google":
            # Google can return the OpenID Connect aliases as userinfo URLs.
            for alias in ("email", "profile"):
                if f"https://www.googleapis.com/auth/userinfo.{alias}" in effective:
                    effective.add(alias)
        elif provider.key == "github":
            # GitHub omits narrower scopes covered by a broader grant.
            if "user" in effective:
                effective.add("read:user")
            if effective.intersection({"admin:org", "write:org"}):
                effective.add("read:org")
        missing = tuple(scope for scope in requested if scope not in effective)
        return requested, granted, missing

    async def _poll_failing(self, provider: str, app: AppDefinition) -> bool:
        if self._store is None or not app.polls:
            return False
        for poll in app.polls:
            raw = await self._store.get_sync(provider, app.key, f"poll:{poll.key}:failures")
            try:
                if int(raw or 0) > 0:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    async def _poll_note(self, provider: str, app: AppDefinition) -> str:
        """The plain sentence the app card shows about its own checks."""
        if self._store is None or not app.polls:
            return ""
        locale = self._config.agent.locale
        if await self._poll_failing(provider, app):
            return render_message("providers.poll_retrying", locale=locale)
        seen = False
        for poll in app.polls:
            if await self._store.get_sync(provider, app.key, f"poll:{poll.key}:last_ok"):
                seen = True
                break
        key = "providers.poll_ok" if seen else "providers.poll_waiting"
        return render_message(key, locale=locale)

    def _poll_interval(self, app: AppDefinition, poll: Any) -> float:
        if app.key == "gmail" and poll.key == "new_mail":
            return self._config.providers.gmail.poll_minutes
        if app.key == "gmail" and poll.key == "reconcile_mail":
            return self._config.providers.gmail.reconcile_minutes
        return poll.every_minutes

    # -- HTTP ---------------------------------------------------------------

    async def request(
        self,
        connection: ProviderConnection,
        method: str,
        url: str,
        *,
        effect: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        read = effect == "read" or method.upper() in ("GET", "HEAD")
        provider = self._provider(connection.provider)
        await self._ensure_access(connection)
        reviewed = current_origin().reference.get("provider")
        if reviewed and reviewed["connection"] != _binding(connection):
            raise ProviderError("The connection changed. Please request a new review.")
        response = await self._send(connection, method, url, **kwargs)
        if not read and response.status_code in (401, 429):
            raise ProviderHTTPError(
                response.status_code,
                "The service refused this action. Please request a new review.",
            )
        if response.status_code == 401 and connection.auth_mode == "oauth":
            await self._refresh(connection)
            response = await self._send(connection, method, url, **kwargs)
        if response.status_code == 401:
            if connection.auth_mode == "token":
                await self._mark_reauth(connection, "the saved token was rejected")
                raise ProviderReauthRequired(f"{provider.name} needs a new token")
            await self._mark_reauth(connection, "the provider rejected the saved sign-in")
            raise ProviderReauthRequired(f"{provider.name} needs to be reconnected")
        if response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0":
            raise ProviderRateLimited(f"{provider.name} is asking me to slow down")
        if response.status_code == 429:
            retry_after = _retry_after(response)
            if retry_after is not None:
                await asyncio.sleep(min(retry_after, _RETRY_AFTER_CAP_SECONDS))
                response = await self._send(connection, method, url, **kwargs)
            if response.status_code == 429:
                raise ProviderRateLimited(f"{provider.name} is asking me to slow down")
        if response.status_code >= 500 and read:
            # a read is safe to retry; a send may have left Aether before
            # the 5xx landed, so its outcome is unknown and it must not run
            # twice. The caller gets the plain failure and the user decides.
            await asyncio.sleep(0.2)
            response = await self._send(connection, method, url, **kwargs)
        if response.status_code >= 400:
            raise ProviderHTTPError(
                response.status_code, _plain_http_error(provider, response.status_code)
            )
        if not response.is_success or response.status_code == 202:
            raise ProviderHTTPError(502, "The service did not confirm completion.")
        return response

    async def _send(
        self, connection: ProviderConnection, method: str, url: str, **kwargs: Any
    ) -> httpx.Response:
        provider = self._provider(connection.provider)
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault(
            "Authorization", f"{connection.token_type or 'Bearer'} {connection.access_token}"
        )
        headers.setdefault("Accept", "application/json")
        try:
            return await self._http.request(method, url, headers=headers, **kwargs)
        except httpx.TimeoutException as exc:
            if method.upper() not in ("GET", "HEAD"):
                raise ProviderHTTPError(
                    504,
                    f"{provider.name} timed out — I can't tell whether that action "
                    "went through; check before trying again",
                ) from exc
            raise ProviderHTTPError(504, f"{provider.name} isn't responding right now") from exc
        except httpx.HTTPError as exc:
            raise ProviderHTTPError(502, f"{provider.name} isn't responding right now") from exc

    async def _ensure_access(self, connection: ProviderConnection) -> None:
        if connection.auth_mode != "oauth":
            return
        if connection.expires_at is None:
            return
        if connection.expires_at <= datetime.now(UTC) + _REFRESH_WINDOW:
            await self._refresh(connection)

    async def _refresh(self, connection: ProviderConnection) -> None:
        provider = self._provider(connection.provider)
        if self._oauth is None or self._store is None:
            raise ProviderNotConfigured("provider connections are disabled")
        # An older refresh must finish before a callback saves additional grants.
        lock = self._locks.setdefault(f"apps:{provider.key}", asyncio.Lock())
        async with lock:
            fresh = await self._store.get(provider.key)
            if fresh is None:
                raise ProviderReauthRequired(f"{provider.name} needs to be reconnected")
            if (
                fresh.expires_at is not None
                and fresh.expires_at > datetime.now(UTC) + _REFRESH_WINDOW
            ):
                _copy_connection(fresh, connection)
                return
            try:
                refreshed = await self._oauth.refresh(provider, fresh)
            except ProviderError as exc:
                await self._mark_reauth(connection, "the saved sign-in couldn't be refreshed")
                if isinstance(exc, ProviderReauthRequired):
                    raise
                raise ProviderReauthRequired(f"{provider.name} needs to be reconnected") from exc
            _copy_connection(refreshed, connection)

    async def _mark_reauth(self, connection: ProviderConnection, error: str) -> None:
        connection.status = "reauth_required"
        connection.last_error = error
        if self._store is not None:
            await self._store.set_status(connection.provider, "reauth_required", error)
        app_key = connection.app or connection.provider
        try:
            await self._audit.append(
                actor="system",
                tool_name=f"{app_key}__reauth",
                decision="error",
                rules_matched="provider:sign-in",
                params={"provider": connection.provider},
                outcome=error,
            )
        except Exception:
            log.exception("recording the reauth audit row failed — continuing")
        await self._fail_pending(
            app_key, f"{app_key} needs reconnecting — the held action did not run"
        )
        # drop this app's tools but keep any other connected app callable
        try:
            await self.register_tools()
        except Exception:
            log.exception("re-registering provider tools after reauth failed — continuing")

    async def _fail_pending(self, app_key: str, reason: str) -> None:
        if self._approvals is None:
            return
        try:
            capability = provider_capability(app_key)
            prefixes = (f"{app_key}__", f"{capability}__", f"{capability}.")
            for prefix in dict.fromkeys(prefixes):
                await self._approvals.fail_pending_matching(prefix, reason)
        except Exception:
            log.exception("failing pending approvals for %s failed — continuing", app_key)

    async def _connection(self, provider: str) -> ProviderConnection:
        connection = await self._connection_or_none(provider)
        if connection is None:
            raise ProviderReauthRequired("that app needs to be connected")
        if connection.status != "active":
            raise ProviderReauthRequired("that app needs to be reconnected")
        return connection

    async def _connection_or_none(self, provider: str) -> ProviderConnection | None:
        if self._store is None:
            return None
        try:
            return await self._store.get(provider)
        except ProviderCryptoError as exc:
            raise ProviderReauthRequired("that app's saved sign-in can't be read") from exc

    # -- helpers ------------------------------------------------------------

    def _provider(self, key: str) -> ProviderDefinition:
        provider = self._definitions.get(key)
        if provider is None:
            raise ProviderNotConfigured(f"unknown provider {key!r}")
        return provider

    def _app(self, key: str) -> tuple[ProviderDefinition, AppDefinition]:
        pair = self._apps.get(key)
        if pair is None:
            raise ProviderNotConfigured(f"unknown app {key!r}")
        return pair

    def redirect_uri(self, provider: ProviderDefinition) -> str:
        base = self._public_base_url or f"http://localhost:{self._port}"
        return f"{base}/api/oauth/{provider.key}/callback"

    async def setup_recipe(self, provider_key: str) -> dict[str, Any]:
        provider = self._provider(provider_key)
        configured = False
        if self._oauth is not None:
            configured = await self._oauth.client_configured(provider)
        return {
            "provider": provider.key,
            "name": provider.name,
            "configured": configured,
            "setup_url": provider.setup_url,
            "setup_steps": list(provider.setup_steps),
            "redirect_uri": self.redirect_uri(provider),
            "client_id_name": provider.client_id_name or "",
            "client_secret_name": provider.client_secret_name or "",
        }

    async def close(self) -> None:
        return None


def _copy_connection(source: ProviderConnection, target: ProviderConnection) -> None:
    for field in (
        "auth_mode",
        "account_label",
        "account_id",
        "access_token",
        "refresh_token",
        "key_id",
        "token_type",
        "scopes",
        "expires_at",
        "refresh_expires_at",
        "status",
        "last_refreshed_at",
        "last_error",
    ):
        setattr(target, field, getattr(source, field))


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _plain_http_error(provider: ProviderDefinition, status: int) -> str:
    if status == 401:
        return f"{provider.name} needs to be reconnected"
    if status == 403:
        return provider.forbidden_plain or f"that action needs more access in {provider.name}"
    if status == 404:
        return provider.not_found_plain or "that item isn't there"
    if status == 429:
        return f"{provider.name} is asking me to slow down"
    return "that didn't work"
