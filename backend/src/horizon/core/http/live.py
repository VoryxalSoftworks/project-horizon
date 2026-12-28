"""`/v1/events`, the one WebSocket of the API (issue #109, 09-api-design §5): what people have open, live.

Every message is a JSON object with a `type`. The client's:

- `authenticate` with the access `token`: the first message, within `HELLO_WITHIN`. Never in the URL, which ends up in
  logs. Sent again with a newer token before the old one ends.
- `subscribe` and `unsubscribe` with a `topic`, such as `plan_version:<id>`.
- `presence` with a `topic`, the cell that the person is on (`at`, or null) and whether they are `editing` it.

The server's are `ready`, `state`, `presence`, `gone` and `error`, and the topic's module says what a state holds.

**The socket ends with its token.** Nobody would check a connection again that is simply left open. So it lives as long
as the token would be accepted by a route, and so does whatever the token says: somebody who was removed, or lost a
role, gets nothing 5 minutes later. The time is checked before each message is sent. A newer token must be of the same
user and tenant, and is looked at anew for what it allows.

**Bounds**, per process: `SOCKETS`, `TENANT_SOCKETS`, `USER_SOCKETS`, `TOPICS` a socket, `MESSAGE` bytes (the server is
started with the same limit, so a larger one is never held in memory) and `BURST` messages, then `PER_SECOND`. A client
that does not take a message within `SEND_WITHIN` is let go.

What a refusal closes the socket with is in `Close`: a client tries again after the ones that pass.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from enum import IntEnum
from typing import Any
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from horizon.core.http.errors import IdentityUnavailable, Unauthenticated
from horizon.core.http.identity import RequestIdentity, socket_identity
from horizon.core.http.rate_limits import RateLimiter
from horizon.core.live import MAX_PLACE, LiveHub, LiveTopic, Viewer

EVENTS = "/v1/events"
HELLO_WITHIN = 5.0  # seconds until the first message has a valid token
SOCKETS, TENANT_SOCKETS, USER_SOCKETS = 2_000, 1_000, 10
TOPICS = 5  # of one socket
MESSAGE = 16 * 1024  # bytes: a token has 8 KiB at most. `--ws-max-size` in infra/docker/api.Dockerfile
PER_SECOND, BURST = 5.0, 20.0  # messages of one client
SEND_WITHIN = 10.0  # seconds

logger = logging.getLogger("horizon.http.live")
router = APIRouter()


class Close(IntEnum):
    """Why the server ended a socket. A client comes back after `TRY_LATER`, and after `EXPIRED` with another token."""

    TRY_LATER = 1013
    INVALID = 4400  # a message that the protocol does not have
    EXPIRED = 4401  # no valid token, or not any more
    FORBIDDEN = 4403  # a token of somebody else
    TOO_MANY = 4429  # sockets of this user or tenant, or messages


class _Closed(Exception):
    def __init__(self, code: Close) -> None:
        super().__init__(code)
        self.code = code


class Sockets:
    """How many are open in this process, and by whom."""

    def __init__(self) -> None:
        self.open = 0
        self.of: Counter[object] = Counter()

    @contextmanager
    def one(self) -> Iterator[None]:
        if self.open >= SOCKETS:
            raise _Closed(Close.TRY_LATER)
        self.open += 1
        try:
            yield
        finally:
            self.open -= 1

    @contextmanager
    def one_of(self, identity: RequestIdentity) -> Iterator[None]:
        tenant = identity.tenant.tenant_id
        user = (tenant, identity.user_id)
        if self.of[tenant] >= TENANT_SOCKETS or self.of[user] >= USER_SOCKETS:
            raise _Closed(Close.TOO_MANY)
        self.of.update((tenant, user))
        try:
            yield
        finally:
            self.of.subtract((tenant, user))
            self.of += Counter()  # drops those at zero


class _Allowance:
    """A bucket of messages in memory."""

    def __init__(self) -> None:
        self.left, self.at = BURST, time.monotonic()

    def spend(self) -> None:
        now = time.monotonic()
        self.left = min(BURST, self.left + (now - self.at) * PER_SECOND)
        self.at = now
        if self.left < 1:
            raise _Closed(Close.TOO_MANY)
        self.left -= 1


@router.websocket(EVENTS)
async def live_events(socket: WebSocket) -> None:
    """Follow what is open, live. See 09-api-design §5."""
    await socket.accept()
    hub, sockets = getattr(socket.app.state, "live", None), getattr(socket.app.state, "live_sockets", None)
    try:
        if not isinstance(hub, LiveHub) or not isinstance(sockets, Sockets):
            raise _Closed(Close.TRY_LATER)
        with sockets.one():
            allowance = _Allowance()
            try:
                async with asyncio.timeout(HELLO_WITHIN):
                    identity, until = await _authenticated(socket, await _message(socket, allowance))
            except TimeoutError:
                raise _Closed(Close.EXPIRED) from None
            with sockets.one_of(identity):
                await _allowed(socket, identity)
                await _Connection(socket, hub, identity, until, allowance).serve()
    except _Closed as closed:
        await _close(socket, closed.code)
    except WebSocketDisconnect:
        pass


async def _close(socket: WebSocket, code: Close) -> None:
    try:
        async with asyncio.timeout(SEND_WITHIN):
            await socket.close(code)
    except (RuntimeError, WebSocketDisconnect, TimeoutError, OSError):
        pass  # the client went first


async def _message(socket: WebSocket, allowance: _Allowance) -> dict[str, Any]:
    received = await socket.receive()
    if received["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(received.get("code") or 1005)
    allowance.spend()
    text = received.get("text")
    if text is None or len(text) > MESSAGE:
        raise _Closed(Close.INVALID)
    try:
        found = json.loads(text)
    except (ValueError, RecursionError):
        raise _Closed(Close.INVALID) from None
    if not isinstance(found, dict):
        raise _Closed(Close.INVALID)
    return found


async def _authenticated(socket: WebSocket, message: dict[str, Any]) -> tuple[RequestIdentity, float | None]:
    token = message.get("token")
    if message.get("type") != "authenticate" or not isinstance(token, str | None):
        raise _Closed(Close.INVALID)
    if token is not None and not token.isascii():  # JSON allows what no header can carry
        raise _Closed(Close.EXPIRED)
    try:
        return await socket_identity(socket, token)
    except Unauthenticated:
        raise _Closed(Close.EXPIRED) from None
    except IdentityUnavailable:
        raise _Closed(Close.TRY_LATER) from None


async def _allowed(socket: WebSocket, identity: RequestIdentity) -> None:
    """Opening a socket and subscribing cost what a request does: each reads for the caller."""
    limiter = getattr(socket.app.state, "rate_limiter", None)
    if isinstance(limiter, RateLimiter):
        decision = await limiter.check(identity)
        if decision is not None and not decision.allowed:
            raise _Closed(Close.TOO_MANY)


class _Connection:
    def __init__(
        self,
        socket: WebSocket,
        hub: LiveHub,
        identity: RequestIdentity,
        until: float | None,
        allowance: _Allowance,
    ) -> None:
        self.socket, self.hub, self.identity, self.until, self.allowance = socket, hub, identity, until, allowance
        self.viewer = Viewer(identity.tenant, identity.user_id)
        self.topics: dict[str, tuple[LiveTopic, UUID]] = {}
        self.renewed = asyncio.Event()

    async def serve(self) -> None:
        self._ready()
        work = [asyncio.create_task(one()) for one in (self._read, self._write, self._expire)]
        try:
            done, _ = await asyncio.wait(work, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()  # raises what ended it
        finally:
            for task in work:
                task.cancel()
            try:
                # Not `gather`: cancelled itself, it raises a cancellation without the message of the one who cancelled,
                # and anyio's scopes then take it for somebody else's.
                await asyncio.wait(work)
                for task in work:
                    if not task.cancelled():
                        task.exception()  # looked at, or asyncio logs it as forgotten
            finally:
                self.hub.leave_all(self.viewer)

    # ---- what the client says ------------------------------------------------------------------------------- #

    async def _read(self) -> None:
        while True:
            message = await _message(self.socket, self.allowance)
            match message.get("type"):
                case "authenticate":
                    await self._renew(message)
                case "subscribe":
                    await self._subscribe(message.get("topic"))
                case "unsubscribe":
                    if (found := self.topics.pop(str(message.get("topic")), None)) is not None:
                        self.hub.leave(self.viewer, found[0].kind, found[1])
                case "presence":
                    self._move(message)
                case _:
                    raise _Closed(Close.INVALID)

    async def _renew(self, message: dict[str, Any]) -> None:
        identity, until = await _authenticated(self.socket, message)
        if (identity.tenant, identity.user_id) != (self.identity.tenant, self.identity.user_id):
            raise _Closed(Close.FORBIDDEN)
        self.identity, self.until = identity, until
        for topic, _ in self.topics.values():
            if topic.permission not in identity.permissions:
                raise _Closed(Close.FORBIDDEN)
        self.renewed.set()
        self._ready()

    async def _subscribe(self, name: object) -> None:
        topic, row = self._topic(name)
        name = f"{topic.kind}:{row}"
        if topic.permission not in self.identity.permissions:
            self._refuse("forbidden", name)
        elif name not in self.topics and len(self.topics) >= TOPICS:
            self._refuse("too_many_topics", name)
        else:
            await _allowed(self.socket, self.identity)
            try:
                found = await self.hub.join(self.viewer, topic, row)
            except Exception as error:  # the store did not answer: the client asks again
                logger.warning("a topic was not opened", extra={"error": type(error).__name__})
                raise _Closed(Close.TRY_LATER) from None
            if found:
                self.topics[name] = (topic, row)
            else:
                self.topics.pop(name, None)
                self._refuse("not_found", name)

    def _topic(self, name: object) -> tuple[LiveTopic, UUID]:
        kind, _, row = name.partition(":") if isinstance(name, str) else ("", "", "")
        topic = self.hub.topics.get(kind)
        try:
            if topic is not None:
                return topic, UUID(row)
        except ValueError:
            pass
        raise _Closed(Close.INVALID)

    def _move(self, message: dict[str, Any]) -> None:
        found = self.topics.get(str(message.get("topic")))
        if found is None:
            return  # said before the topic was left, or refused
        topic, row = found
        at, editing = message.get("at"), message.get("editing", False)
        try:
            place = None if at is None else topic.place(at)
        except ValueError:
            raise _Closed(Close.INVALID) from None
        if not isinstance(editing, bool):
            raise _Closed(Close.INVALID)
        if place is not None and len(json.dumps(place)) > MAX_PLACE:
            place = None  # they are there, without saying where
        self.hub.move(self.viewer, topic.kind, row, place, editing=editing)

    # ---- what it is told -------------------------------------------------------------------------------------- #

    def _ready(self) -> None:
        ends = None if self.until is None else max(0, int(self.until - time.time()))
        self.viewer.tell({"type": "ready", "ends_in": ends})

    def _refuse(self, code: str, name: str) -> None:
        self.viewer.tell({"type": "error", "topic": name, "code": code})

    def _check(self) -> None:
        if self.until is not None and time.time() >= self.until:
            raise _Closed(Close.EXPIRED)

    async def _write(self) -> None:
        viewer = self.viewer
        while True:
            await viewer.wake.wait()
            viewer.wake.clear()
            while viewer.outbox:
                self._check()
                message = viewer.outbox.pop(next(iter(viewer.outbox)))
                try:
                    async with asyncio.timeout(SEND_WITHIN):
                        await self.socket.send_text(json.dumps(message, separators=(",", ":")))
                except (TimeoutError, OSError, RuntimeError):
                    raise WebSocketDisconnect(1006) from None

    async def _expire(self) -> None:
        """Ends the socket with its token, also when there is nothing to send."""
        while True:
            self._check()
            self.renewed.clear()
            left = None if self.until is None else self.until - time.time()
            try:
                async with asyncio.timeout(left):
                    await self.renewed.wait()
            except TimeoutError:
                continue  # `_check` says so, by the clock of the token
