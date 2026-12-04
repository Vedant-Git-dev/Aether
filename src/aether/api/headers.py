"""Private HTTP responses are never stored by a browser, proxy or cache.

The route handlers already set no-store where they remember to; this boundary
also covers errors, 304s and media so a locked tab cannot reuse a cached body.
It sits inside Starlette's server-error layer, so an unhandled exception would
otherwise escape it and produce a bare 500, which is why the call is guarded
here as well.
"""

from __future__ import annotations

import logging

from fastapi import Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_PRIVATE_PREFIXES = ("/api/", "/v1/")
log = logging.getLogger("aether.api")

_HTTP_CODES = {
    400: "bad_field",
    401: "unauthorized",
    403: "denied",
    409: "conflict",
    423: "locked",
    429: "rate_limited",
    503: "unavailable",
}


async def private_http_error(request: Request, exc: HTTPException):
    if not request.url.path.startswith(_PRIVATE_PREFIXES):
        return await http_exception_handler(request, exc)
    code = _HTTP_CODES.get(exc.status_code, "bad_field")
    return JSONResponse({"code": code}, status_code=exc.status_code)


async def private_validation_error(request: Request, exc: RequestValidationError):
    if not request.url.path.startswith(_PRIVATE_PREFIXES):
        return await request_validation_exception_handler(request, exc)
    return JSONResponse({"code": "bad_field"}, status_code=400)


class PrivateNoStore:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(_PRIVATE_PREFIXES):
            await self.app(scope, receive, send)
            return

        started = False

        async def stamp(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, stamp)
        except Exception:
            if started:
                raise
            log.error("unhandled private request error")
            response = JSONResponse(
                {"code": "unavailable"}, status_code=500, headers={"Cache-Control": "no-store"}
            )
            await response(scope, receive, send)
