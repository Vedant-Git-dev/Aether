"""FastAPI app factory + startup wiring."""

from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
import sys
import threading
import tracemalloc
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path

import httpx
from fastapi import FastAPI, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from . import __version__, restart
from .api import router as api_router
from .api.headers import PrivateNoStore, private_http_error, private_validation_error
from .config import LEGACY_SERVING_ENV, BootstrapSettings, Settings
from .db_resilience import CircuitBreaker
from .logging_setup import configure_logging, configure_serving_logging
from .memory.db import create_pool, run_migrations
from .memory.storage import StorageGuardError, enforce_schema
from .vault.chat_setup import reply_to_bot_dm
from .vault.discord_ingress import watch_discord
from .vault.errors import VaultProtocolError
from .vault.fcm import (
    DEFAULT_WAKE_RELAY_URL,
    FcmWakeSender,
    GoogleWakeSender,
    RelayWakeSender,
    WakeRelay,
)
from .vault.http import router as vault_router
from .vault.ingress import Ingress, sealed_destination, watch_ingress
from .vault.keyed_work import (
    PrivateRoutes,
    ShellCors,
    surface_setting,
    watch_provider_refresh,
    watch_schedules,
)
from .vault.runtime import VaultRuntime
from .vault.schema import KEY_BYTES, b64u_decode
from .vault.signing import RequestSigner
from .vault.store import VaultStore
from .vault.telegram_ingress import watch_telegram

log = logging.getLogger("aether.main")

WEB_DIR = Path(__file__).parent / "web"


class StartupError(RuntimeError):
    """Fatal misconfiguration — boot refuses to continue."""


def _release_bootstrap() -> BootstrapSettings:
    obsolete = sorted(
        name
        for name in os.environ
        if name.upper() in LEGACY_SERVING_ENV
        or name.upper().startswith(("AETHER_ENCRYPTION_KEY", "AETHER_TOKEN_ENCRYPTION_KEY"))
    )
    obsolete.extend(
        name for name in (".env", "config.yaml", "config.generated.yaml") if os.path.lexists(name)
    )
    if obsolete:
        raise StartupError("Remove legacy serving inputs before startup: " + ", ".join(obsolete))
    return BootstrapSettings()


def create_app(
    settings: Settings | BootstrapSettings | None = None,
    config_path: str | None = None,
) -> FastAPI:
    configure_logging()
    if settings is None:
        bootstrap = _release_bootstrap()
    else:
        bootstrap = BootstrapSettings(
            database_url=settings.database_url,
            vault_request_signing_key=settings.vault_request_signing_key,
            vault_pending_wait_seconds=settings.vault_pending_wait_seconds,
            vault_fcm_service_account=settings.vault_fcm_service_account,
            vault_wake_relay_origin=settings.vault_wake_relay_origin,
            vault_serve_wake_relay=settings.vault_serve_wake_relay,
            vault_ingress_quota_bytes=settings.vault_ingress_quota_bytes,
            vault_ingress_identity_key=settings.vault_ingress_identity_key,
            telegram_bot_token=settings.telegram_bot_token,
            telegram_ingress_owners=settings.telegram_ingress_owners,
            discord_bot_token=settings.discord_bot_token,
            discord_ingress_owners=settings.discord_ingress_owners,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not bootstrap.database_url:
            raise StartupError("DATABASE_URL is required.")
        try:
            signer = (
                RequestSigner.from_scalar(bootstrap.vault_request_signing_key)
                if bootstrap.vault_request_signing_key
                else None
            )
        except ValueError:
            raise StartupError("AETHER_VAULT_REQUEST_SIGNING_KEY is invalid.") from None

        # A surface listens when its owners are configured, whether the token
        # arrives from the environment or is pasted into the panel later: the
        # worker asks the vault for the live toggle and token on every pass.
        telegram_owners = bool(bootstrap.telegram_ingress_owners)
        discord_owners = bool(bootstrap.discord_ingress_owners)
        identity_key = None
        if telegram_owners or discord_owners:
            try:
                identity_key = b64u_decode(
                    bootstrap.vault_ingress_identity_key, field="ingress identity", length=KEY_BYTES
                )
            except VaultProtocolError:
                raise StartupError(
                    "AETHER_VAULT_INGRESS_IDENTITY_KEY must be 32 random bytes in unpadded base64url"
                    " when Telegram or Discord ingress is enabled."
                ) from None

        pool = await create_pool(bootstrap.database_url, breaker=CircuitBreaker())
        try:
            await run_migrations(pool)
            await enforce_schema(pool, "enforce")
            ingress = Ingress(
                pool,
                quota_bytes=bootstrap.vault_ingress_quota_bytes,
                apply=sealed_destination(config_path),
            )
            provider_workers = []
            channels = []
            serving = lambda: runtime.serving()  # noqa: E731 — bound, not called
            reply = partial(reply_to_bot_dm, serving)
            if telegram_owners:
                channels.append("telegram")
                provider_workers.append(
                    partial(
                        watch_telegram,
                        ingress,
                        bootstrap.telegram_ingress_owners,
                        surface_setting(
                            serving,
                            pool,
                            "telegram",
                            config_path,
                            fallback=bootstrap.telegram_bot_token,
                        ),
                        reply=reply,
                    )
                )
            if discord_owners:
                channels.append("discord")
                provider_workers.append(
                    partial(
                        watch_discord,
                        ingress,
                        bootstrap.discord_ingress_owners,
                        surface_setting(
                            serving,
                            pool,
                            "discord",
                            config_path,
                            fallback=bootstrap.discord_bot_token,
                        ),
                        reply=reply,
                    )
                )
            async with httpx.AsyncClient(timeout=8, trust_env=False) as push_http:
                try:
                    direct_sender = (
                        FcmWakeSender(bootstrap.vault_fcm_service_account, push_http)
                        if bootstrap.vault_fcm_service_account
                        else None
                    )
                except (ValueError, TypeError, KeyError, AttributeError):
                    raise StartupError("AETHER_VAULT_FCM_SERVICE_ACCOUNT is invalid.") from None
                if bootstrap.vault_serve_wake_relay and direct_sender is None:
                    raise StartupError("The wake relay requires a Firebase service account.")
                app.state.wake_relay = (
                    WakeRelay(direct_sender) if bootstrap.vault_serve_wake_relay else None
                )
                send_wake = direct_sender
                relay_origin = bootstrap.vault_wake_relay_origin
                if send_wake is None and relay_origin:
                    try:
                        send_wake = RelayWakeSender(relay_origin, push_http)
                    except VaultProtocolError:
                        raise StartupError("AETHER_VAULT_WAKE_RELAY_ORIGIN is invalid.") from None
                relay_url = bootstrap.vault_wake_relay_url
                if relay_url is None and relay_origin is None:
                    relay_url = DEFAULT_WAKE_RELAY_URL
                if send_wake is None and relay_url:
                    try:
                        send_wake = GoogleWakeSender(relay_url, push_http)
                    except ValueError:
                        raise StartupError("AETHER_VAULT_WAKE_RELAY_URL is invalid.") from None
                runtime = VaultRuntime(
                    VaultStore(pool),
                    signer,
                    pending_wait=bootstrap.vault_pending_wait_seconds,
                    send_wake=send_wake,
                    leader_workers=tuple(provider_workers),
                    ingress_identity_key=identity_key,
                )
                async with runtime:
                    app.state.pool = pool
                    app.state.vault_runtime = runtime
                    app.state.ingress = ingress
                    app.state.bot_chat_channels = tuple(channels)
                    schedules = asyncio.create_task(watch_schedules(runtime, pool, config_path))
                    refreshes = asyncio.create_task(watch_provider_refresh(runtime, pool))
                    drain = asyncio.create_task(watch_ingress(runtime, ingress))
                    workers = (schedules, refreshes, drain)
                    try:
                        yield
                    finally:
                        for worker in workers:
                            worker.cancel()
                        for worker in workers:
                            with suppress(asyncio.CancelledError):
                                await worker
        except StorageGuardError as exc:
            raise StartupError(str(exc)) from exc
        finally:
            await pool.close()

    app = FastAPI(title="Aether", version=__version__, lifespan=lifespan)
    app.add_exception_handler(HTTPException, private_http_error)
    app.add_exception_handler(RequestValidationError, private_validation_error)
    app.add_middleware(PrivateRoutes, config_path=config_path)
    app.add_middleware(PrivateNoStore)
    # Outermost: answer the packaged shell's preflight before any gate runs.
    app.add_middleware(ShellCors)
    app.include_router(api_router)
    app.include_router(vault_router)
    # the panel is a Vite build artifact (source lives in webapp/) — serve it
    # when present, and say so plainly when it isn't, so a fresh checkout
    # boots without the mount crashing on a directory it doesn't have
    panel_built = (WEB_DIR / "index.html").is_file()
    if panel_built:
        app.mount("/assets", StaticFiles(directory=WEB_DIR), name="web-assets")

    @app.get("/healthz")
    @app.get("/health")  # some pingers default here; same plain 200
    async def healthz() -> dict:
        """Plain 200 — this is the endpoint the external uptime pinger hits."""
        return {"ok": True}

    @app.get("/")
    async def index() -> Response:
        if not panel_built:
            return PlainTextResponse(
                "panel not built — run: cd webapp && npm install && npm run build",
                status_code=503,
            )
        return FileResponse(WEB_DIR / "index.html")

    return app


def _harden_serving_process() -> None:
    faulthandler.disable()
    tracemalloc.stop()
    sys.setprofile(None)
    sys.settrace(None)
    threading.setprofile(None)
    threading.settrace(None)
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
            raise StartupError("Could not disable serving-process dumps.")


def main() -> None:
    """Console entry point (`aether` / `uv run aether`). A serve loop, not a
    single run: a chat-made llm.* change arms restart.request(), which flips
    this server's should_exit once the current turn has had time to land its
    words; the loop then serves a fresh app (fresh lifespan, fresh boot
    merge) without the process ever leaving the container — nobody restarts
    Aether by hand. A real SIGINT/SIGTERM never arms a restart, so the loop
    exits."""
    import uvicorn

    _harden_serving_process()
    configure_serving_logging()
    while True:
        try:
            port = int(os.environ.get("PORT", "8000"))
            server = uvicorn.Server(
                uvicorn.Config(
                    create_app(),
                    host=os.environ.get("AETHER_LISTEN_HOST", "0.0.0.0"),
                    port=port,
                    log_config=None,
                    access_log=False,
                )
            )
        except StartupError as exc:
            log.error("%s", exc)
            raise SystemExit(1) from None
        except Exception:
            log.error("Serving startup failed.")
            raise SystemExit(1) from None
        restart.register(server)
        server.run()
        if not restart.take_pending():
            break
