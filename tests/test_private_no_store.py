"""The private no-store boundary, including errors no handler expected."""

from __future__ import annotations

import httpx
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse

from aether.api.headers import PrivateNoStore


def _app() -> Starlette:
    app = Starlette()
    app.add_middleware(PrivateNoStore)

    async def ok(request):
        return PlainTextResponse("fine")

    async def boom(request):
        raise RuntimeError("boom")

    app.add_route("/api/ok", ok)
    app.add_route("/api/boom", boom)
    app.add_route("/page", boom)
    return app


def _client(app: Starlette) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


async def test_handled_private_responses_are_no_store() -> None:
    async with _client(_app()) as client:
        response = await client.get("/api/ok")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"


async def test_unhandled_private_errors_are_no_store() -> None:
    async with _client(_app()) as client:
        response = await client.get("/api/boom")
        assert response.status_code == 500
        assert response.json() == {"code": "unavailable"}
        assert response.headers["cache-control"] == "no-store"


async def test_public_errors_keep_the_default_shape() -> None:
    async with _client(_app()) as client:
        response = await client.get("/page")
        assert response.status_code == 500
        assert "cache-control" not in response.headers
