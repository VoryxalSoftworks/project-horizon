"""A limit on request bodies, applied before anything reads them.

FastAPI reads a JSON body whole, into memory, before it resolves the route's dependencies, the caller's
identity included. Without a limit, a caller with no token could send gigabytes and exhaust the process. Every
body of `/v1` is small JSON (files go to the lake by pre-signed URL), so one limit fits them all, but for the groups of
SCIM, which name each member (`horizon.core.http.scim.body_limit_of`).

A declared `Content-Length` over the limit is refused at once; a body without one (chunked) is counted as it
arrives and refused as soon as it passes the limit. The answer is the problem `413 request_too_large`.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from horizon.core.http.errors import RequestTooLarge
from horizon.core.http.problems import problem
from horizon.core.http.scim import body_limit_of

MAX_BODY = 1024 * 1024  # bytes


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_body: int = MAX_BODY) -> None:
        self._app = app
        self._max = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        limit = body_limit_of(scope["path"], self._max)
        if _declared_length(scope) > limit:
            await self._refuse(scope, receive, send, limit)
            return
        seen = 0
        refused = False

        async def counted() -> Message:
            nonlocal seen, refused
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    refused = True
                    await self._refuse(scope, receive, send, limit)
                    return {"type": "http.disconnect"}  # the app stops reading; its own answer is dropped below
            return message

        async def guarded(message: Message) -> None:
            if not refused:
                await send(message)

        await self._app(scope, counted, guarded)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send, limit: int) -> None:
        detail = f"a request body is at most {limit} bytes"
        response = problem(RequestTooLarge, detail=detail, instance=Request(scope).url.path)
        await response(scope, receive, send)


def _declared_length(scope: Scope) -> int:
    for name, value in scope["headers"]:
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return 0  # the server rejects a malformed length itself
    return 0
