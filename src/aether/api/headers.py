"""Private HTTP responses are never stored by a browser, proxy or cache.

The route handlers already set no-store where they remember to; this boundary
also covers errors, 304s and media so a locked tab cannot reuse a cached body.
It sits inside Starlette's server-error layer, so an unhandled exception would
otherwise escape it and produce a bare 500, which is why the call is guarded
here as well.
"""

from __future__ import annotations

import logging

from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_PRIVATE_PREFIXES = ("/api/", "/v1/")
log = logging.getLogger("aether.api")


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
        except Exception as exc:
            if started:
                raise
            log.error("unhandled private request error (%s)", type(exc).__name__)
            response = PlainTextResponse(
                "Internal Server Error", status_code=500, headers={"Cache-Control": "no-store"}
            )
            await response(scope, receive, send)
