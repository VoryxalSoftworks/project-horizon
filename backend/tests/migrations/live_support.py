"""A browser tab's side of the live socket (issue #109), for the tests that need a database."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from horizon.core.http.identity import RequestIdentity
from horizon.core.http.live import EVENTS
from horizon.core.permissions import VIEWER
from horizon.core.tenancy import TenantContext

WITHIN = 15.0  # seconds a message may take: when Valkey is too slow once, it is asked again 5 s later (live.SELDOM)


class Tab:
    """A browser tab with a socket to one API process, over ASGI in the test's own loop."""

    def __init__(self, app: FastAPI, tenant: TenantContext, user: str, *roles: str) -> None:
        self.app = app
        self.identity = RequestIdentity(tenant, user, frozenset(roles or (VIEWER,)))
        self.said: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.heard: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.all: list[dict[str, Any]] = []
        self.said.put_nowait({"type": "websocket.connect"})

    async def run(self) -> None:
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "path": EVENTS,
            "raw_path": EVENTS.encode(),
            "root_path": "",
            "scheme": "ws",
            "query_string": b"",
            "headers": [],
            "client": ("test", 1),
            "server": ("test", 80),
            "subprotocols": [],
            "state": {"identity": self.identity},
        }
        await self.app(scope, self.said.get, self.heard.put)

    async def say(self, **message: Any) -> None:  # noqa: ANN401
        await self.said.put({"type": "websocket.receive", "text": json.dumps(message)})

    async def hear(self, wanted: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        """The next message that is so; the others are kept in `all`."""
        async with asyncio.timeout(WITHIN):
            while True:
                event = await self.heard.get()
                if event["type"] != "websocket.send":
                    assert event["type"] == "websocket.accept", event
                    continue
                message = json.loads(event["text"])
                self.all.append(message)
                if wanted(message):
                    return message

    async def state(self, **wanted: Any) -> dict[str, Any]:  # noqa: ANN401
        return await self.hear(lambda one: one["type"] == "state" and one.items() >= wanted.items())

    async def people(self, wanted: Callable[[list[dict[str, Any]]], bool]) -> dict[str, Any]:
        return await self.hear(
            lambda one: one["type"] == "presence" and one["people"] is not None and wanted(one["people"])
        )

    async def quiet(self, seconds: float) -> list[dict[str, Any]]:
        """What comes in this time."""
        found = []
        try:
            async with asyncio.timeout(seconds):
                while True:
                    event = await self.heard.get()
                    if event["type"] == "websocket.send":
                        found.append(json.loads(event["text"]))
        except TimeoutError:
            return found


@asynccontextmanager
async def tab(app: FastAPI, tenant: TenantContext, user: str, *roles: str) -> AsyncIterator[Tab]:
    one = Tab(app, tenant, user, *roles)
    task = asyncio.create_task(one.run())
    await one.say(type="authenticate")
    await one.hear(lambda message: message["type"] == "ready")
    try:
        yield one
    finally:
        await one.said.put({"type": "websocket.disconnect", "code": 1001})
        await asyncio.wait_for(task, WITHIN)
