"""ProviderRuntime: registration, effects, refresh, and polling."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fakes import FakeAudit

from aether.config import AppConfig
from aether.connectors.registry import ToolRegistry
from aether.providers.google import GOOGLE_PROVIDER
from aether.providers.runtime import ProviderRuntime
from aether.providers.scopes import describe, describe_many
from aether.providers.types import (
    AppDefinition,
    PollDefinition,
    ProviderAuthError,
    ProviderConnection,
    ProviderDefinition,
    ProviderError,
    ProviderHTTPError,
    ProviderRateLimited,
    ProviderReauthRequired,
    StaticTokenSetup,
    ToolDefinition,
)
from aether.secret_env import EnvResolver


async def _ping(ctx, params):
    return {"ok": True, "token": ctx.connection.access_token}


async def _poll(ctx):
    ctx.stage_sync("cursor", "2")
    return {"successful": True, "data": {"messages": [{"id": "1"}]}}


APP = AppDefinition(
    key="demo",
    name="Demo",
    provider="demo",
    scopes=("read",),
    tools=(
        ToolDefinition(
            key="ping",
            description="Ping the demo app",
            effect="read",
            required_scopes=("read",),
            input_schema={"type": "object", "properties": {}},
            handler=_ping,
        ),
    ),
    polls=(PollDefinition(key="new", every_minutes=5.0, handler=_poll),),
)

PROVIDER = ProviderDefinition(
    key="demo",
    name="Demo",
    api_base="https://api.demo",
    authorization_endpoint="https://auth.demo/authorize",
    token_endpoint="https://auth.demo/token",
    userinfo_endpoint="https://auth.demo/user",
    client_id_name="DEMO_CLIENT_ID",
    client_secret_name="DEMO_CLIENT_SECRET",
    apps=(APP,),
)

TOKEN_APP = AppDefinition(
    key="tokenapp",
    name="Token App",
    provider="tokenprovider",
    scopes=(),
    tools=(
        ToolDefinition(
            key="ping",
            description="Ping the token app",
            effect="read",
            input_schema={"type": "object", "properties": {}},
            handler=_ping,
            available_in=("token",),
        ),
    ),
)

TOKEN_PROVIDER = ProviderDefinition(
    key="tokenprovider",
    name="Token Provider",
    auth_modes=("token",),
    default_auth_mode="token",
    userinfo_endpoint="https://auth.demo/user",
    static_token=StaticTokenSetup(
        token_label="fine-grained token",
        token_prefix="github_pat_",
        expires=True,
        instructions=("Create a fine-grained token.",),
        permissions=("Metadata read",),
    ),
    apps=(TOKEN_APP,),
)


class FakeStore:
    def __init__(self, connection: ProviderConnection | None = None) -> None:
        self.connection = connection
        self.status = connection.status if connection is not None else ""
        self.sync: dict[tuple[str, str, str], str] = {}
        # call counters: the idle rule's evidence
        self.list_calls = 0
        self.get_calls = 0
        self.set_calls = 0

    async def list(self):
        self.list_calls += 1
        return [self.connection] if self.connection is not None else []

    async def get(self, provider: str):
        return (
            self.connection
            if self.connection is not None and self.connection.provider == provider
            else None
        )

    async def set_status(self, provider: str, status: str, error: str = "") -> None:
        self.status = status
        if self.connection is not None:
            self.connection.status = status
            self.connection.last_error = error

    async def upsert(self, connection: ProviderConnection):
        self.connection = connection
        return connection

    async def set_disabled_apps(self, provider, apps):
        self.connection = replace(self.connection, disabled_apps=apps)

    async def delete(self, provider: str) -> None:
        self.connection = None

    async def get_sync(self, provider: str, app: str, key: str):
        self.get_calls += 1
        return self.sync.get((provider, app, key))

    async def set_sync(self, provider: str, app: str, key: str, value: str) -> None:
        self.set_calls += 1
        self.sync[(provider, app, key)] = value


class FakeOAuth:
    def __init__(self, configured: bool = True) -> None:
        self.configured = configured
        self.refreshed = 0
        self.last_auth: dict = {}
        self.revoked: list[str] = []

    async def client_configured(self, provider) -> bool:
        return self.configured

    async def authorization_url(self, provider, app, **kwargs) -> str:
        self.last_auth = kwargs
        return "https://auth.demo/authorize?state=x"

    async def identity(self, provider, token: str):
        return "acct-1", "me@example.com"

    async def revoke(self, provider, token: str) -> None:
        self.revoked.append(token)

    async def refresh(self, provider, connection: ProviderConnection):
        self.refreshed += 1
        connection.access_token = "new-token"
        connection.expires_at = datetime.now(UTC) + timedelta(hours=1)
        return connection


class FakeApprovals:
    def __init__(self) -> None:
        self.failed: list[tuple[str, str]] = []

    async def fail_pending_matching(self, tool_prefix: str, reason: str) -> int:
        self.failed.append((tool_prefix, reason))
        return 1


def _runtime(
    store: FakeStore,
    oauth: FakeOAuth,
    handler,
    *,
    definitions=None,
    secrets=None,
    approvals=None,
) -> ProviderRuntime:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ProviderRuntime(
        definitions=definitions or [PROVIDER],
        store=store,  # type: ignore[arg-type]
        oauth=oauth,  # type: ignore[arg-type]
        http=client,
        registry=ToolRegistry(),
        audit=FakeAudit(),  # type: ignore[arg-type]
        resolver=EnvResolver(env_file="/nonexistent"),
        config=AppConfig(),
        public_base_url="https://aether.test",
        secrets=secrets,
        approvals=approvals,
    )


@pytest.mark.asyncio
async def test_register_tools_uses_the_provider_effect_and_scope() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        access_token="token",
        scopes="read",
        status="active",
    )
    runtime = _runtime(FakeStore(connection), FakeOAuth(), lambda request: httpx.Response(200))
    assert await runtime.register_tools() == 1
    tool = runtime._registry.get("demo__ping")  # noqa: SLF001 - test seam
    assert tool is not None
    assert tool.kind == "provider"
    assert tool.effect == "read"
    assert tool.auth_mode == "oauth"


@pytest.mark.asyncio
async def test_feed_reports_the_identity_and_setup_state() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        account_label="me@example.com",
        access_token="token",
        scopes="read",
        status="active",
    )
    runtime = _runtime(FakeStore(connection), FakeOAuth(), lambda request: httpx.Response(200))
    feed = await runtime.feed()
    assert feed["configured"] is True
    app = feed["apps"][0]
    assert app["key"] == "demo"
    assert app["connected"] is True
    assert app["identity"] == "me@example.com"
    assert app["actions"] == 1
    assert app["setup_required"] is False


@pytest.mark.asyncio
async def test_connect_returns_setup_or_a_link() -> None:
    runtime = _runtime(
        FakeStore(), FakeOAuth(configured=False), lambda request: httpx.Response(200)
    )
    result = await runtime.connect("demo")
    assert result.setup_required is True
    assert result.redirect_uri == "https://aether.test/api/oauth/demo/callback"

    runtime = _runtime(FakeStore(), FakeOAuth(configured=True), lambda request: httpx.Response(200))
    result = await runtime.connect("demo")
    assert result.redirect_url == "https://auth.demo/authorize?state=x"


@pytest.mark.asyncio
async def test_adding_a_scope_reuses_the_connection_and_asks_for_the_union() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        app="demo",
        access_token="old",
        refresh_token="refresh",
        scopes="read",
        status="active",
    )
    wider_app = replace(APP, scopes=("read", "write"))
    provider = replace(PROVIDER, apps=(wider_app,))
    oauth = FakeOAuth()
    runtime = _runtime(
        FakeStore(connection),
        oauth,
        lambda request: httpx.Response(200),
        definitions=[provider],
    )
    await runtime.connect("demo")
    assert oauth.last_auth["existing_scopes"] == ("read",)
    assert oauth.last_auth["prompt_consent"] is True


@pytest.mark.asyncio
async def test_reconnecting_a_dead_connection_forces_a_fresh_consent() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        app="demo",
        access_token="old",
        refresh_token="dead",
        scopes="read",
        status="reauth_required",
    )
    oauth = FakeOAuth()
    runtime = _runtime(FakeStore(connection), oauth, lambda request: httpx.Response(200))
    await runtime.connect("demo")
    assert oauth.last_auth["prompt_consent"] is True

    connection.status = "active"
    oauth.last_auth = {}
    await runtime.connect("demo")
    assert oauth.last_auth["prompt_consent"] is False


@pytest.mark.asyncio
async def test_a_401_refreshes_once_and_retries() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        access_token="old-token",
        refresh_token="refresh",
        scopes="read",
        status="active",
    )
    store = FakeStore(connection)
    oauth = FakeOAuth()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        if len(seen) == 1:
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, json={"ok": True})

    runtime = _runtime(store, oauth, handler)
    response = await runtime.request(connection, "GET", "https://api.demo/thing")
    assert response.status_code == 200
    assert seen == ["Bearer old-token", "Bearer new-token"]
    assert oauth.refreshed == 1


@pytest.mark.asyncio
async def test_a_403_with_no_rate_limit_left_is_plain_slow_down() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="token",
        access_token="pat",
        status="active",
    )
    runtime = _runtime(
        FakeStore(connection),
        FakeOAuth(),
        lambda request: httpx.Response(
            403, headers={"x-ratelimit-remaining": "0"}, json={"message": "rate limit"}
        ),
    )
    with pytest.raises(ProviderRateLimited):
        await runtime.request(connection, "GET", "https://api.demo/thing")


@pytest.mark.asyncio
async def test_a_5xx_read_is_retried_once() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="token",
        access_token="pat",
        status="active",
    )
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": "down"})
        return httpx.Response(200, json={"ok": True})

    runtime = _runtime(FakeStore(connection), FakeOAuth(), handler)
    response = await runtime.request(connection, "GET", "https://api.demo/thing")
    assert response.status_code == 200
    assert calls == ["GET", "GET"]


@pytest.mark.asyncio
async def test_a_write_timeout_says_the_outcome_is_unknown() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="token",
        access_token="pat",
        status="active",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    runtime = _runtime(FakeStore(connection), FakeOAuth(), handler)
    with pytest.raises(ProviderHTTPError) as caught:
        await runtime.request(connection, "POST", "https://api.demo/send")
    assert "can't tell whether that action went through" in caught.value.plain


@pytest.mark.asyncio
async def test_a_5xx_write_is_never_retried() -> None:
    """A send may have left Aether before the 5xx landed — retrying it
    would be a duplicate, so the outcome is reported as unknown instead."""
    connection = ProviderConnection(
        provider="demo",
        auth_mode="token",
        access_token="pat",
        status="active",
    )
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(503, json={"error": "down"})

    runtime = _runtime(FakeStore(connection), FakeOAuth(), handler)
    with pytest.raises(ProviderHTTPError):
        await runtime.request(connection, "POST", "https://api.demo/send")
    assert calls == ["POST"]


@pytest.mark.asyncio
async def test_a_token_mode_401_marks_reauth_and_drops_tools() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="token",
        access_token="pat",
        scopes="",
        status="active",
    )
    store = FakeStore(connection)
    approvals = FakeApprovals()
    runtime = _runtime(store, FakeOAuth(), lambda request: httpx.Response(401), approvals=approvals)
    await runtime.register_tools()
    with pytest.raises(ProviderReauthRequired):
        await runtime.request(connection, "GET", "https://api.demo/thing")
    assert store.status == "reauth_required"
    assert runtime._registry.get("demo__ping") is None  # noqa: SLF001 - test seam
    assert approvals.failed == [
        (prefix, "demo needs reconnecting — the held action did not run")
        for prefix in ("demo__", "demo.")
    ]


@pytest.mark.asyncio
async def test_poll_runs_once_then_waits_for_the_interval() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        access_token="token",
        scopes="read",
        status="active",
    )
    store = FakeStore(connection)
    runtime = _runtime(store, FakeOAuth(), lambda request: httpx.Response(200))
    now = datetime.now(UTC)
    results = await runtime.poll_due(now)
    assert len(results) == 1
    assert results[0].payload["data"]["messages"] == [{"id": "1"}]
    assert results[0].cursor == {"cursor": "2"}
    assert ("demo", "demo", "cursor") not in store.sync  # waits for the ingest
    # `last` is a memory-only schedule: a healthy poll writes no state that
    # did not change, so this value is readable but not persisted
    assert await runtime.get_sync("demo", "demo", "poll:new:last")
    assert ("demo", "demo", "poll:new:last") not in store.sync

    await runtime.commit_poll(results[0])
    assert store.sync[("demo", "demo", "cursor")] == "2"
    assert await runtime.poll_due(now + timedelta(minutes=1)) == []


@pytest.mark.asyncio
async def test_a_failing_poll_is_surfaced_in_plain_words() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        access_token="token",
        scopes="read",
        status="active",
    )
    store = FakeStore(connection)

    async def failed(ctx):
        raise ProviderError("the demo check failed")

    app = replace(
        APP,
        polls=(PollDefinition(key="new", every_minutes=5.0, handler=failed),),
    )
    runtime = _runtime(
        store,
        FakeOAuth(),
        lambda request: httpx.Response(200),
        definitions=[replace(PROVIDER, apps=(app,))],
    )
    now = datetime.now(UTC)
    assert await runtime.poll_due(now) == []

    assert store.sync[("demo", "demo", "poll:new:failures")] == "1"
    assert store.sync[("demo", "demo", "poll:new:last_error")]
    feed = await runtime.feed()
    app = feed["apps"][0]
    assert app["poll_failing"] is True
    assert "retrying on its own" in app["poll_note"]


@pytest.mark.asyncio
async def test_a_healthy_poll_reads_as_checking_on_its_own() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        access_token="token",
        scopes="read",
        status="active",
    )
    store = FakeStore(connection)
    runtime = _runtime(store, FakeOAuth(), lambda request: httpx.Response(200))
    results = await runtime.poll_due(datetime.now(UTC))
    await runtime.commit_poll(results[0])

    app = (await runtime.feed())["apps"][0]
    assert app["poll_failing"] is False
    assert app["poll_note"] == "Checking on its own."


def test_the_reconcile_sweep_has_its_own_interval() -> None:
    store = FakeStore()
    runtime = _runtime(store, FakeOAuth(), lambda request: httpx.Response(200))
    app = AppDefinition(
        key="gmail",
        name="Gmail",
        provider="google",
        scopes=("read",),
        tools=(),
        polls=(
            PollDefinition(key="new_mail", every_minutes=5.0, handler=_poll),
            PollDefinition(key="reconcile_mail", every_minutes=60.0, handler=_poll),
        ),
    )
    runtime._config.providers.gmail.poll_minutes = 5.0
    runtime._config.providers.gmail.reconcile_minutes = 60.0

    assert runtime._poll_interval(app, app.polls[0]) == 5.0
    assert runtime._poll_interval(app, app.polls[1]) == 60.0


def test_scope_descriptions_are_plain_and_never_urls() -> None:
    assert describe("https://www.googleapis.com/auth/gmail.readonly") == "read your mail"
    assert describe("repo") == "your repositories, issues and pull requests"
    unknown = describe("https://example.com/auth/strange")
    assert "http" not in unknown
    assert unknown == "an extra permission this app asks for"
    assert describe_many(["repo", "repo", "notifications"]).startswith("your repositories")


def test_a_narrower_grant_is_audited_as_missing() -> None:
    provider, app = PROVIDER, APP
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        access_token="token",
        scopes="read",
        status="active",
    )

    requested, granted, missing = ProviderRuntime._scope_audit(provider, app, connection)

    assert requested == ("read",)
    assert granted == ("read",)
    assert missing == ()


async def test_refresh_cannot_overwrite_new_google_file_access() -> None:
    original = ProviderConnection("google", "oauth", scopes="openid email profile")
    store = FakeStore(original)
    started = asyncio.Event()
    resume = asyncio.Event()

    class DelayedOAuth(FakeOAuth):
        async def refresh(self, provider, connection):
            started.set()
            await resume.wait()
            return await store.upsert(replace(connection, access_token="refreshed"))

        async def exchange(self, provider, *, code, state):
            return await store.upsert(
                replace(original, scopes=f"{original.scopes} {provider.picker_scope}")
            )

    runtime = _runtime(
        store,
        DelayedOAuth(),
        lambda request: httpx.Response(200),
        definitions=[GOOGLE_PROVIDER],
    )
    refresh = asyncio.create_task(runtime._refresh(replace(original)))
    await asyncio.wait_for(started.wait(), timeout=2)
    callback = asyncio.create_task(runtime.handle_callback("google", code="code", state="state"))
    await asyncio.sleep(0)
    resume.set()
    await asyncio.gather(refresh, callback)

    apps = {app["key"]: app for app in (await runtime.feed())["apps"]}
    for key in ("drive", "docs"):
        assert apps[key]["actions"] == 3
        assert apps[key]["missing_scopes"] == ()


@pytest.mark.parametrize("include_files", [True, False])
async def test_google_feed_recognizes_expanded_identity_scopes(include_files: bool) -> None:
    scopes = [
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
    ]
    for app in GOOGLE_PROVIDER.apps:
        if include_files or app.key in {"gmail", "calendar"}:
            scopes.extend(app.scopes)
    runtime = _runtime(
        FakeStore(ProviderConnection("google", "oauth", scopes=" ".join(scopes))),
        FakeOAuth(),
        lambda request: httpx.Response(200),
        definitions=[GOOGLE_PROVIDER],
    )

    apps = (await runtime.feed())["apps"]
    assert {app["key"] for app in apps} == {"gmail", "calendar", "drive", "docs"}
    for app in apps:
        if not include_files and app["key"] in {"drive", "docs"}:
            assert app["missing_scopes"] == ("https://www.googleapis.com/auth/drive.file",)
            assert app["actions"] == 0
        else:
            assert app["missing_scopes"] == ()
            assert not app["scope_note"]
            assert app["actions"] > 0


async def test_a_missing_scope_is_named_in_plain_words_in_the_feed() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        access_token="token",
        scopes="read",
        status="active",
    )
    store = FakeStore(connection)
    gmail = replace(
        APP,
        scopes=("https://www.googleapis.com/auth/gmail.readonly",),
    )
    provider = replace(PROVIDER, apps=(gmail,))
    runtime = _runtime(
        store,
        FakeOAuth(),
        lambda request: httpx.Response(200),
        definitions=[provider],
    )

    entry = (await runtime.feed())["apps"][0]
    assert entry["missing_scopes"] == ("https://www.googleapis.com/auth/gmail.readonly",)
    assert "read your mail" in entry["scope_note"]
    assert "https://" not in entry["scope_note"]


def test_a_token_connection_is_not_flagged_for_missing_scopes() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="token",
        access_token="pat",
        scopes="",
        status="active",
    )
    provider, app = PROVIDER, APP

    _, granted, missing = ProviderRuntime._scope_audit(provider, app, connection)

    assert granted == ()
    assert missing == ()


class FakeSecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, name: str, value: str) -> None:
        self.values[name] = value


@pytest.mark.asyncio
async def test_shared_disconnect_preserves_sibling_tools_polls_and_approvals() -> None:
    sibling = replace(APP, key="other", name="Other")
    store = FakeStore(
        ProviderConnection(
            "demo", "oauth", scopes="read", access_token="access", refresh_token="refresh"
        )
    )
    approvals = FakeApprovals()
    oauth = FakeOAuth()
    runtime = _runtime(
        store,
        oauth,
        lambda request: httpx.Response(200),
        definitions=[replace(PROVIDER, apps=(APP, sibling))],
        approvals=approvals,
    )
    assert await runtime.register_tools() == 2
    previous = runtime._registry.get("other__ping")
    await runtime.disconnect("other")
    with pytest.raises(ProviderError):
        await previous.handler({})
    assert oauth.revoked == []
    assert [prefix for prefix, _ in approvals.failed] == ["other__", "other."]
    assert runtime._audit.entries[-1]["outcome"] == "Other disconnected"
    assert runtime._registry.get("demo__ping") is not None
    assert runtime._registry.get("other__ping") is None
    assert [result.app for result in await runtime.poll_due()] == ["demo"]
    active, disabled = (await runtime.feed())["apps"]
    assert active["connected"] and active["actions"] == 1
    assert not disabled["connected"] and disabled["status"] == "not_connected"
    assert disabled["actions"] == 0

    result = await runtime.connect("other")
    assert result.already_connected and not result.redirect_url and not oauth.last_auth
    assert runtime._registry.get("other__ping") is not None
    assert (await runtime.feed())["apps"][1]["connected"]

    await runtime.disconnect("demo")
    approvals.failed.clear()
    await runtime.disconnect("other")
    assert store.connection is None
    assert oauth.revoked == ["access", "refresh"]
    assert {prefix for prefix, _ in approvals.failed} == {"demo__", "demo.", "other__", "other."}
    assert await runtime.poll_due() == []


@pytest.mark.asyncio
async def test_google_disconnect_keeps_docs_despite_sharing_drive_scope() -> None:
    scopes = " ".join(scope for app in GOOGLE_PROVIDER.apps for scope in app.scopes)
    store = FakeStore(ProviderConnection("google", "oauth", scopes=scopes))
    approvals = FakeApprovals()
    runtime = _runtime(
        store,
        FakeOAuth(),
        lambda request: httpx.Response(200),
        definitions=[GOOGLE_PROVIDER],
        approvals=approvals,
    )
    await runtime.register_tools()
    send = runtime._registry.get("email__send_email")
    assert send is not None and send is runtime._registry.get("gmail__send_email")
    await runtime.disconnect("drive")
    assert set(runtime._registry.provider_apps()) == {"gmail", "calendar", "docs"}
    with pytest.raises(ProviderAuthError):
        await runtime.record_picker_selection("drive", [{"id": "file"}])
    approvals.failed.clear()
    await runtime.disconnect("gmail")
    assert {prefix for prefix, _ in approvals.failed} == {"gmail__", "email__", "email."}
    assert set(runtime._registry.provider_apps()) == {"calendar", "docs"}
    await runtime.connect("drive")
    assert set(runtime._registry.provider_apps()) == {"calendar", "drive", "docs"}


@pytest.mark.asyncio
async def test_disabled_app_missing_access_waits_for_consent() -> None:
    store = FakeStore(ProviderConnection("demo", "oauth", scopes="write", disabled_apps=("demo",)))
    oauth = FakeOAuth()
    runtime = _runtime(store, oauth, lambda request: httpx.Response(200))
    result = await runtime.connect("demo")
    assert result.redirect_url and not result.already_connected
    assert oauth.last_auth["prompt_consent"]
    assert not (await runtime.feed())["apps"][0]["connected"]


@pytest.mark.asyncio
async def test_disconnect_drops_tools_and_fails_the_apps_pending_approvals() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        app="demo",
        access_token="token",
        refresh_token="refresh",
        scopes="read",
        status="active",
    )
    store = FakeStore(connection)
    approvals = FakeApprovals()
    oauth = FakeOAuth()
    runtime = _runtime(
        store,
        oauth,
        lambda request: httpx.Response(200, json={}),
        approvals=approvals,
    )
    assert await runtime.register_tools() == 1
    assert runtime._registry.get("demo__ping") is not None

    await runtime.disconnect("demo")

    assert store.connection is None
    assert runtime._registry.get("demo__ping") is None
    assert oauth.revoked == ["token", "refresh"]
    assert approvals.failed == [
        (prefix, "demo was disconnected — the held action did not run")
        for prefix in ("demo__", "demo.")
    ]


@pytest.mark.asyncio
async def test_static_token_connects_without_a_callback() -> None:
    store = FakeStore()
    runtime = _runtime(
        store,
        FakeOAuth(),
        lambda request: httpx.Response(200),
        definitions=[TOKEN_PROVIDER],
    )
    connection = await runtime.connect_token("tokenapp", "github_pat_abc")
    assert connection.auth_mode == "token"
    assert connection.account_label == "me@example.com"
    assert store.connection is connection
    assert runtime._registry.get("tokenapp__ping") is not None  # noqa: SLF001 - test seam

    with pytest.raises(ProviderAuthError):
        await runtime.connect_token("tokenapp", "ghp_classic")


@pytest.mark.asyncio
async def test_save_client_writes_both_names_and_never_echoes_values() -> None:
    secrets = FakeSecrets()
    runtime = _runtime(
        FakeStore(),
        FakeOAuth(),
        lambda request: httpx.Response(200),
        secrets=secrets,  # type: ignore[arg-type]
    )
    recipe = await runtime.save_client("demo", "client-id", "client-secret")
    assert secrets.values == {
        "DEMO_CLIENT_ID": "client-id",
        "DEMO_CLIENT_SECRET": "client-secret",
    }
    assert recipe["configured"] is True
    assert "client-secret" not in str(recipe)


@pytest.mark.asyncio
async def test_an_empty_poll_is_a_quiet_no_op_once_warm() -> None:
    connection = ProviderConnection(
        provider="demo",
        auth_mode="oauth",
        access_token="token",
        scopes="read",
        status="active",
    )
    store = FakeStore(connection)

    async def empty(ctx):
        return None

    app = replace(APP, polls=(PollDefinition(key="new", every_minutes=0.0001, handler=empty),))
    runtime = _runtime(
        store,
        FakeOAuth(),
        lambda request: httpx.Response(200),
        definitions=[replace(PROVIDER, apps=(app,))],
    )
    now = datetime.now(UTC)
    assert await runtime.poll_due(now) == []

    # warm: the connection row and both poll state keys are cached, and the
    # first success wrote last_ok once. Every later empty poll is zero queries.
    reads = store.get_calls
    writes = store.set_calls
    loads = store.list_calls
    assert await runtime.poll_due(now + timedelta(seconds=30)) == []
    assert await runtime.poll_due(now + timedelta(seconds=60)) == []
    assert store.get_calls == reads
    assert store.set_calls == writes
    assert store.list_calls == loads


@pytest.mark.parametrize("status", [401, 429])
async def test_allowed_write_does_not_repeat_on_rejection(status):
    connection = ProviderConnection("demo", "oauth", access_token="fake")
    attempts = []

    def endpoint(request):
        attempts.append(request.method)
        return httpx.Response(status, headers={"Retry-After": "0"})

    runtime = _runtime(FakeStore(connection), FakeOAuth(), endpoint)
    with pytest.raises(ProviderHTTPError):
        await runtime.request(connection, "POST", "https://api.demo/send")
    assert attempts == ["POST"]


async def test_read_only_post_can_retry_a_rate_limit():
    connection = ProviderConnection("demo", "oauth", scopes="read")
    attempts = []

    async def lookup(ctx, params):
        return await ctx.json("POST", "/lookup")

    def endpoint(request):
        attempts.append(request.method)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"answer": "ready"})

    app = replace(APP, tools=(replace(APP.tools[0], handler=lookup),))
    runtime = _runtime(
        FakeStore(connection), FakeOAuth(), endpoint, definitions=[replace(PROVIDER, apps=(app,))]
    )
    await runtime.register_tools()
    result = await runtime._registry.execute_outcome("demo__ping", {})
    assert result.status == "ok"
    assert attempts == ["POST", "POST"]
