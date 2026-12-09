"""The panel's real serving guard, exercised without a database.

The browser fixture accepts the legacy header so the panel's UI can be driven;
this test covers what the production app actually does: only a bearer that
matches a live panel session is admitted, and routes the panel calls but the
serving allowlist does not cover yet answer with a protocol code.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from aether.vault.http import router as vault_router
from aether.vault.keyed_work import PrivateRoutes
from aether.vault.schema import SHELL_ORIGIN

SESSION = base64.urlsafe_b64encode(b"a" * 32).rstrip(b"=").decode()


def _session(**overrides):
    row = {
        "state": "available",
        "epoch": 3,
        "vault_id": b"v" * 32,
        "device_id": b"d" * 32,
        "generation": 1,
    }
    row.update(overrides)
    return row


def _runtime(session, epoch: int = 3):
    installation = SimpleNamespace(
        origin="http://panel.test",
        vault_id=session["vault_id"],
        device_id=session["device_id"],
        epoch=epoch,
        generation=1,
        entries={},
    )
    store = SimpleNamespace(active_session=_active(session), installation=_no_installation)
    return SimpleNamespace(
        store=store,
        delegate=SimpleNamespace(access_revision=_no_delegate),
        serving=lambda: SimpleNamespace(installation=installation),
    )


def _active(session):
    async def active_session(token_hash, kind):
        return session if session is not None else None

    return active_session


async def _no_installation():
    return None


async def _no_delegate(_vault):
    return "0-setup"


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://panel.test",
    )


def _guard_app(session):
    app = Starlette()
    app.state.vault_runtime = _runtime(session)
    app.add_middleware(PrivateRoutes, config_path=None)

    async def audit(request):
        return JSONResponse({"entries": []})

    app.add_route("/api/audit", audit)
    return app


async def test_the_legacy_header_is_rejected_by_the_real_guard() -> None:
    async with _client(_guard_app(_session())) as client:
        response = await client.get("/api/audit", headers={"x-aether-token": SESSION})
        assert response.status_code == 401
        assert response.json() == {"code": "unauthorized"}
        assert response.headers["cache-control"] == "no-store"


async def test_a_query_token_is_not_a_way_in() -> None:
    async with _client(_guard_app(_session())) as client:
        response = await client.get(f"/api/audit?token={SESSION}")
        assert response.status_code == 401
        assert response.json() == {"code": "unauthorized"}


async def test_a_cross_origin_bearer_is_refused_and_the_shell_origin_is_not() -> None:
    async with _client(_guard_app(_session())) as client:
        hostile = await client.get(
            "/api/audit",
            headers={"authorization": f"Bearer {SESSION}", "origin": "https://evil.example"},
        )
        assert hostile.status_code == 401
        shell = await client.get(
            "/api/audit",
            headers={"authorization": f"Bearer {SESSION}", "origin": SHELL_ORIGIN},
        )
        # The origin is admitted, then the fixture lacks an operations key.
        assert shell.status_code == 423
        assert shell.json() == {"code": "category_unavailable"}


async def test_a_scoped_bearer_reaches_the_binding_stage() -> None:
    async with _client(_guard_app(_session())) as client:
        response = await client.get("/api/audit", headers={"authorization": f"Bearer {SESSION}"})
        # The session is accepted before checking the required operations key.
        assert response.status_code == 423
        assert response.json() == {"code": "category_unavailable"}


async def test_a_locked_session_reports_locked_and_a_stale_epoch_reports_stale() -> None:
    async with _client(_guard_app(_session(state="locked"))) as client:
        response = await client.get("/api/audit", headers={"authorization": f"Bearer {SESSION}"})
        assert response.status_code == 423
        assert response.json() == {"code": "locked"}

    async with _client(_guard_app(_session(epoch=2))) as client:
        response = await client.get("/api/audit", headers={"authorization": f"Bearer {SESSION}"})
        assert response.status_code == 409
        assert response.json() == {"code": "stale_generation"}


def _status_app(session):
    app = FastAPI()
    app.state.vault_runtime = _runtime(session)
    app.include_router(vault_router)
    return app


async def test_status_answers_a_bearer_session_and_ignores_the_legacy_header() -> None:
    async with _client(_status_app(_session())) as client:
        response = await client.get(
            "/api/v1/vault/status", headers={"authorization": f"Bearer {SESSION}"}
        )
        assert response.status_code == 200
        assert response.json() == {"state": "available", "epoch": 3}
        assert response.headers["X-Aether-Vault-Access"] == "0-setup"

        legacy = await client.get("/api/v1/vault/status", headers={"x-aether-token": SESSION})
        assert legacy.status_code == 200
        assert legacy.json()["pairing_required"] is True
        assert "server_kid" not in legacy.json()
