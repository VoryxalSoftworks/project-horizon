"""The live socket and its hub (issue #109), without a database or Valkey: a topic made here, whose rows the tests
change. What needs both is in `tests/migrations/test_live_plans.py`."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Collection, Iterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect
from test_access_tokens import AUDIENCE, ISSUER, TENANT, Provider

from horizon.core import live as hubs
from horizon.core.http import live
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.identity import RequestIdentity
from horizon.core.http.live import Close, Sockets, router
from horizon.core.live import LiveHub, TopicState, Viewer, pace
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.valkey import ValkeyUnavailable

OTHER = uuid.UUID("11111111-3f4e-4d0c-9a51-7f3a2e1c5d10")
ROW = uuid.UUID("22222222-3f4e-4d0c-9a51-7f3a2e1c5d10")
ACME = TenantContext(TENANT)


class Rows:
    """A topic whose rows are `states`, by tenant."""

    kind = "row"
    permission = Permission.DATA_READ

    def __init__(self) -> None:
        self.states: dict[tuple[uuid.UUID, uuid.UUID], TopicState] = {(TENANT, ROW): self.state(1)}
        self.reads: list[int] = []  # how many rows each one asked for
        self.broken = False
        self.held: asyncio.Event | None = None  # what the next read waits for, and only that one

    @staticmethod
    def state(seq: int, *, moving: bool = False) -> TopicState:
        return TopicState((seq,), {"seq": seq}, moving)

    def place(self, sent: object) -> dict[str, Any]:
        if not isinstance(sent, dict):
            raise ValueError("not a cell")
        return sent

    async def read(self, work: Any, context: TenantContext, ids: Collection[uuid.UUID]) -> Mapping[Any, TopicState]:  # noqa: ANN401
        self.reads.append(len(ids))
        if self.broken:
            raise OSError("no database")
        found = {id_: self.states[context.tenant_id, id_] for id_ in ids if (context.tenant_id, id_) in self.states}
        if (held := self.held) is not None:
            self.held = None
            await held.wait()
        return found

    async def emails(self, work: Any, context: TenantContext, users: Collection[str]) -> Mapping[str, str]:  # noqa: ANN401
        return {}


class Live:
    def __init__(self, http: TestClient, app: FastAPI, rows: Rows, provider: Provider) -> None:
        self.http, self.app, self.rows, self.provider = http, app, rows, provider

    def open(self) -> WebSocketTestSession:
        return self.http.websocket_connect(live.EVENTS)

    def hello(self, socket: WebSocketTestSession, **claims: Any) -> None:  # noqa: ANN401
        socket.send_json({"type": "authenticate", "token": self.provider.token(**claims)})

    def tenant(self, tenant_id: uuid.UUID) -> dict[str, Any]:
        return {"tenant_organizations": {"other": {"tenant_id": [str(tenant_id)]}}}


def closed_with(socket: WebSocketTestSession) -> int:
    """What the socket ends with, whatever comes before."""
    with pytest.raises(WebSocketDisconnect) as ended:
        while True:
            socket.receive_json()
    return ended.value.code


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    monkeypatch.setattr(hubs, "TICK", 0.01)
    monkeypatch.setattr(hubs, "SOON", 0.01)
    rows, provider = Rows(), Provider()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)) as http,
            LiveHub(UnitOfWork(None), None, [rows]).running() as hub,  # type: ignore[arg-type]
        ):
            app.state.token_verifier = AccessTokenVerifier(issuer=ISSUER, audience=AUDIENCE, http=http)
            app.state.live = hub
            app.state.live_sockets = Sockets()
            yield

    app = FastAPI(lifespan=lifespan)
    app.include_router(router)
    with TestClient(app) as http:
        yield Live(http, app, rows, provider)


def follow(row: uuid.UUID = ROW) -> dict[str, str]:
    return {"type": "subscribe", "topic": f"row:{row}"}


# ---- who ------------------------------------------------------------------------------------------------------ #


def test_a_socket_says_nothing_before_a_valid_token(server: Live) -> None:
    for first in (follow(), {"type": "authenticate", "token": 3}, {"type": "presence"}):
        with server.open() as socket:
            socket.send_json(first)
            assert closed_with(socket) == Close.INVALID
    wrong = [
        {"type": "authenticate"},
        {"type": "authenticate", "token": "nonsense"},
        {"type": "authenticate", "token": "\ud800"},  # no header can carry it
        {"type": "authenticate", "token": f"hzk_{TENANT.hex}_{ROW.hex}_secret"},  # an API key
        {"type": "authenticate", "token": server.provider.token(exp=int(time.time()) - 60)},
        {"type": "authenticate", "token": server.provider.token(aud="another")},
    ]
    for first in wrong:
        with server.open() as socket:
            socket.send_json(first)
            assert closed_with(socket) == Close.EXPIRED
    assert server.rows.reads == []


def test_a_socket_without_a_token_does_not_stay(server: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "HELLO_WITHIN", 0.05)
    with server.open() as socket:
        assert closed_with(socket) == Close.EXPIRED


def test_the_state_comes_at_once_and_again_when_it_changes(server: Live) -> None:
    with server.open() as socket:
        server.hello(socket)
        assert 200 < socket.receive_json()["ends_in"] <= 330
        socket.send_json(follow())
        assert socket.receive_json() == {"type": "state", "topic": f"row:{ROW}", "seq": 1, "pace": 2}
        server.rows.states[TENANT, ROW] = Rows.state(2)
        server.app.state.live.changed(ACME, "row", ROW)
        assert socket.receive_json()["seq"] == 2
        del server.rows.states[TENANT, ROW]
        server.app.state.live.changed(ACME, "row", ROW)
        assert socket.receive_json() == {"type": "gone", "topic": f"row:{ROW}"}


def test_another_tenants_row_is_one_that_does_not_exist(server: Live) -> None:
    with server.open() as socket:
        server.hello(socket, **server.tenant(OTHER))
        socket.receive_json()
        for row in (ROW, uuid.uuid4()):
            socket.send_json(follow(row))
            assert socket.receive_json() == {"type": "error", "topic": f"row:{row}", "code": "not_found"}


def test_a_role_that_may_not_read_opens_nothing(server: Live) -> None:
    with server.open() as socket:
        server.hello(socket, resource_access={})
        socket.receive_json()
        socket.send_json(follow())
        assert socket.receive_json()["code"] == "forbidden"
    assert server.rows.reads == []


def test_the_socket_ends_with_its_token_and_lives_on_with_a_newer_one(server: Live) -> None:
    soon = {"exp": int(time.time()) - live_leeway() + 2}  # accepted for one to two seconds more
    with server.open() as socket:
        server.hello(socket, **soon)
        assert closed_with(socket) == Close.EXPIRED
    with server.open() as socket:
        server.hello(socket, **{"exp": int(time.time()) - live_leeway() + 2})
        socket.receive_json()
        server.hello(socket)
        assert socket.receive_json()["ends_in"] > 200
        time.sleep(2.1)
        socket.send_json(follow())
        assert socket.receive_json()["seq"] == 1


def live_leeway() -> int:
    from horizon.core.http.access_tokens import LEEWAY

    return LEEWAY


def test_nothing_is_sent_once_the_token_has_ended(server: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when the timer that ends the socket is late."""

    async def never(self: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(live._Connection, "_expire", never)
    with server.open() as socket:
        server.hello(socket, exp=int(time.time()) - live_leeway() + 2)
        socket.receive_json()
        socket.send_json(follow())
        assert socket.receive_json()["seq"] == 1
        time.sleep(2.1)
        server.rows.states[TENANT, ROW] = Rows.state(2)
        server.app.state.live.changed(ACME, "row", ROW)
        with pytest.raises(WebSocketDisconnect) as ended:
            socket.receive_json()
        assert ended.value.code == Close.EXPIRED


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "somebody-else"},
        {"tenant_organizations": {"other": {"tenant_id": [str(OTHER)]}}},
        {"resource_access": {}},  # the role was taken away
    ],
)
def test_a_newer_token_of_somebody_else_or_with_less_ends_the_socket(server: Live, claims: dict[str, Any]) -> None:
    with server.open() as socket:
        server.hello(socket)
        socket.receive_json()
        socket.send_json(follow())
        socket.receive_json()
        server.hello(socket, **claims)
        assert closed_with(socket) == Close.FORBIDDEN


# ---- bounds --------------------------------------------------------------------------------------------------- #


def test_the_sockets_of_a_user_a_tenant_and_the_process_have_a_limit(
    server: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(live, "USER_SOCKETS", 1)
    monkeypatch.setattr(live, "TENANT_SOCKETS", 2)
    monkeypatch.setattr(live, "SOCKETS", 3)

    def refused(**claims: Any) -> int:  # noqa: ANN401
        with server.open() as socket:
            server.hello(socket, **claims)
            return closed_with(socket)

    with server.open() as first:
        server.hello(first)
        first.receive_json()
        assert refused() == Close.TOO_MANY  # of the user
        with server.open() as second:
            server.hello(second, sub="second")
            second.receive_json()
            assert refused(sub="third") == Close.TOO_MANY  # of the tenant
            with server.open() as third:
                server.hello(third, **server.tenant(OTHER))
                third.receive_json()
                with server.open() as fourth:
                    assert closed_with(fourth) == Close.TRY_LATER  # of the process, before any token
    with server.open() as again:
        server.hello(again)
        assert again.receive_json()["type"] == "ready"
    assert server.app.state.live_sockets.open == 0
    assert not server.app.state.live_sockets.of


def test_a_client_that_says_too_much_or_nonsense_is_let_go(server: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    nonsense = ["{", "[]", '{"type":"shout"}', json.dumps(follow() | {"topic": "row:1"}), "x" * (live.MESSAGE + 1)]
    for said in nonsense:
        with server.open() as socket:
            server.hello(socket)
            socket.send_text(said)
            assert closed_with(socket) == Close.INVALID
    monkeypatch.setattr(live, "PER_SECOND", 0.0)
    with server.open() as socket:
        server.hello(socket)
        for _ in range(int(live.BURST)):
            socket.send_json({"type": "unsubscribe", "topic": "row:x"})
        assert closed_with(socket) == Close.TOO_MANY


def test_a_socket_follows_a_few_topics_at_most(server: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "TOPICS", 1)
    second = uuid.uuid4()
    server.rows.states[TENANT, second] = Rows.state(1)
    with server.open() as socket:
        server.hello(socket)
        socket.receive_json()
        socket.send_json(follow())
        socket.receive_json()
        socket.send_json(follow(second))
        assert socket.receive_json()["code"] == "too_many_topics"
        socket.send_json({"type": "unsubscribe", "topic": f"row:{ROW}"})
        socket.send_json(follow(second))
        assert socket.receive_json()["topic"] == f"row:{second}"


def test_a_store_that_does_not_answer_sends_the_client_back_later(server: Live) -> None:
    server.rows.broken = True
    with server.open() as socket:
        server.hello(socket)
        socket.send_json(follow())
        assert closed_with(socket) == Close.TRY_LATER
    assert server.app.state.live._tenants == {}


class Gone:
    """A socket whose client has just left."""

    async def receive(self) -> dict[str, Any]:
        await asyncio.sleep(0.01)
        return {"type": "websocket.disconnect", "code": 1001}

    async def send_text(self, text: str) -> None:
        pass


def test_a_socket_cancelled_while_it_ends_leaves_the_hub_and_passes_the_cancellation_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client goes, and the server stops before the socket's own tasks have ended. What cancels tells its own
    cancellation by the message (anyio's scopes do): one without it would escape from them."""

    async def scenario() -> None:
        rows = Rows()
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]

            async def interrupted(self: live._Connection) -> None:
                try:
                    await asyncio.Event().wait()
                finally:
                    serving.cancel("the server stops")

            monkeypatch.setattr(live._Connection, "_expire", interrupted)
            identity = RequestIdentity(ACME, "somebody")
            connection = live._Connection(Gone(), hub, identity, None, live._Allowance())  # type: ignore[arg-type]
            assert await hub.join(connection.viewer, rows, ROW)
            serving = asyncio.create_task(connection.serve())
            with pytest.raises(asyncio.CancelledError) as ended:
                await serving
            assert ended.value.args == ("the server stops",)
            assert hub._tenants == {}

    asyncio.run(scenario())


# ---- the hub -------------------------------------------------------------------------------------------------- #


async def until(done: Any) -> None:  # noqa: ANN401
    async with asyncio.timeout(10):  # no interval of the hub
        while not done():
            await asyncio.sleep(0.005)


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TICK", "SOON"):
        monkeypatch.setattr(hubs, name, 0.005)
    monkeypatch.setattr(hubs, "READ_WITHIN", 60.0)  # longer than `until`, for the reads that a test holds


@pytest.mark.usefixtures("quick")
def test_a_slow_client_costs_one_message_and_gets_the_newest() -> None:
    async def scenario() -> None:
        rows = Rows()
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]
            slow = Viewer(ACME, "slow")
            assert await hub.join(slow, rows, ROW)
            for seq in range(2, 30):
                rows.states[TENANT, ROW] = Rows.state(seq)
                hub.changed(ACME, "row", ROW)
                await until(lambda seq=seq: slow.outbox["state", f"row:{ROW}"]["seq"] == seq)
                assert len(slow.outbox) == 1

    asyncio.run(scenario())


@pytest.mark.usefixtures("quick")
def test_an_older_state_never_replaces_a_newer_one_and_the_same_is_sent_once() -> None:
    async def scenario() -> None:
        rows = Rows()
        rows.states[TENANT, ROW] = Rows.state(5)
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]
            viewer = Viewer(ACME, "somebody")
            assert await hub.join(viewer, rows, ROW)
            viewer.outbox.clear()
            for seq in (4, 5):
                rows.states[TENANT, ROW] = Rows.state(seq)
                before = len(rows.reads)
                hub.changed(ACME, "row", ROW)
                await until(lambda before=before: len(rows.reads) > before)
                await asyncio.sleep(0.02)
                assert viewer.outbox == {}

    asyncio.run(scenario())


@pytest.mark.usefixtures("quick")
def test_a_lost_hint_is_covered_by_the_sweep_and_work_that_goes_on_is_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def seen(sweep: float, often: float, *, moving: bool) -> bool:
        monkeypatch.setattr(hubs, "SWEEP", sweep)
        monkeypatch.setattr(hubs, "OFTEN", often)
        rows = Rows()
        rows.states[TENANT, ROW] = Rows.state(1, moving=moving)
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]
            viewer = Viewer(ACME, "somebody")
            assert await hub.join(viewer, rows, ROW)
            rows.states[TENANT, ROW] = Rows.state(2)  # and nobody says so
            await asyncio.sleep(0.2)
            return bool(viewer.outbox["state", f"row:{ROW}"]["seq"] == 2)

    assert asyncio.run(seen(0.05, 60, moving=False))
    assert asyncio.run(seen(60, 0.05, moving=True))
    assert not asyncio.run(seen(60, 0.05, moving=False))  # neither: the two above are what covers it


@pytest.mark.usefixtures("quick")
def test_many_viewers_and_rows_of_a_tenant_are_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(hubs, "SWEEP", 60)
        rows = Rows()
        ids = [uuid.uuid4() for _ in range(20)]
        rows.states |= {(TENANT, id_): Rows.state(1) for id_ in ids}
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]
            viewers = [Viewer(ACME, f"user-{n}") for n in range(200)]
            for place, viewer in enumerate(viewers):
                assert await hub.join(viewer, rows, ids[place % 20])
            await asyncio.sleep(0.05)
            rows.reads.clear()
            for id_ in ids:
                rows.states[TENANT, id_] = Rows.state(2)
                hub.changed(ACME, "row", id_)
            await until(lambda: all(list(one.outbox.values())[0]["seq"] == 2 for one in viewers))
            assert rows.reads == [20]
            for viewer in viewers:
                hub.leave_all(viewer)
            assert hub._tenants == {}

    asyncio.run(scenario())


class Signs:
    """Valkey's side of who is there, in memory: the signs of one row. `broken`: it does not answer."""

    def __init__(self, *, broken: bool = False) -> None:
        self.broken = broken
        self.of: dict[str, str] = {}

    async def evalsha(self, script: Any, keys: Any, args: Any) -> Any:  # noqa: ANN401
        if self.broken:
            raise ValkeyUnavailable("TimeoutError")
        if script is hubs._PUT:
            self.of[args[0]] = args[1]
            return 1
        return list(self.of.values())

    async def run(self, *command: Any) -> None:  # noqa: ANN401
        if self.broken:
            raise ValkeyUnavailable("TimeoutError")
        if command[0] == "HDEL":
            self.of.pop(command[2], None)


@pytest.mark.usefixtures("quick")
def test_nobody_is_told_of_people_before_the_row_is_known() -> None:
    """A slow read: the others see who comes meanwhile, who is told of nobody until the row is known to exist."""

    async def scenario() -> None:
        rows, signs = Rows(), Signs()
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]
            hub._commands = signs  # type: ignore[assignment]
            first, second = Viewer(ACME, "first"), Viewer(ACME, "second")

            def seen_by(viewer: Viewer) -> list[str]:
                told = viewer.outbox.get(("presence", f"row:{ROW}"), {"people": []})
                return [one["user_id"] for one in told["people"]]

            assert await hub.join(first, rows, ROW)
            rows.held = release = asyncio.Event()
            joining = asyncio.create_task(hub.join(second, rows, ROW))
            await until(lambda: seen_by(first) == ["second"])
            # One pass tells everybody in the room, so the second viewer's turn has been too.
            assert not joining.done()
            assert second.outbox == {}
            release.set()
            assert await joining
            assert [kind for kind, _ in second.outbox] == ["state", "presence"]  # at once, and in this order
            assert seen_by(second) == ["first"]

    asyncio.run(scenario())


@pytest.mark.usefixtures("quick")
@pytest.mark.parametrize("broken", [False, True])
def test_a_row_that_does_not_exist_is_refused_and_nothing_else_is_said(broken: bool) -> None:  # noqa: FBT001
    """A slow read: meanwhile the hub looks at the people and at the row, and has nothing to say of either."""

    async def scenario() -> None:
        rows, signs = Rows(), Signs(broken=broken)
        missing = uuid.uuid4()
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]
            hub._commands = signs  # type: ignore[assignment]
            viewer = Viewer(ACME, "somebody")
            rows.held = release = asyncio.Event()
            joining = asyncio.create_task(hub.join(viewer, rows, missing))
            await until(lambda: rows.reads == [1])
            tenant = hub._tenants[TENANT]
            (room,) = tenant.rooms.values()
            await until(lambda: room.viewers[viewer].shown)  # the hub knows who is there, or that it does not
            assert viewer.outbox == {}
            assert broken or list(signs.of) == [viewer.id]
            hub.changed(ACME, "row", missing)  # so that the hub reads the row too
            await until(lambda: tenant.at_work is not None and tenant.at_work.done())
            assert rows.reads == [1, 1]
            assert viewer.outbox == {}
            assert not joining.done()
            release.set()
            assert not await joining
            assert viewer.outbox == {}
            assert hub._tenants == {}
            await until(lambda: not signs.of)  # the sign is withdrawn

    asyncio.run(scenario())


@pytest.mark.usefixtures("quick")
def test_a_row_deleted_while_somebody_joins_is_gone_without_waiting_for_the_sweep() -> None:
    async def scenario() -> None:
        rows = Rows()
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]
            viewer = Viewer(ACME, "somebody")
            rows.held = release = asyncio.Event()
            joining = asyncio.create_task(hub.join(viewer, rows, ROW))
            await until(lambda: rows.reads == [1])  # it found the row, and its answer is slow
            del rows.states[TENANT, ROW]
            tenant = hub._tenants[TENANT]
            hub.changed(ACME, "row", ROW)
            await until(lambda: tenant.at_work is not None and tenant.at_work.done())
            assert viewer.outbox == {}
            release.set()
            assert await joining
            await until(lambda: list(viewer.outbox) == [("gone", f"row:{ROW}")])  # sooner than `SWEEP`
            assert hub._tenants == {}

    asyncio.run(scenario())


@pytest.mark.usefixtures("quick")
def test_a_missing_row_is_not_read_again_and_again_while_somebody_joins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Work went on when the row was deleted, and who still joins keeps the room open."""
    monkeypatch.setattr(hubs, "OFTEN", 0.005)

    async def scenario() -> None:
        rows = Rows()
        async with LiveHub(UnitOfWork(None), None, [rows]).running() as hub:  # type: ignore[arg-type]
            first, second = Viewer(ACME, "first"), Viewer(ACME, "second")
            assert await hub.join(first, rows, ROW)
            rows.held = release = asyncio.Event()
            joining = asyncio.create_task(hub.join(second, rows, ROW))
            await until(lambda: rows.held is None)  # the hub has had no reason to read: it is `join` that waits
            rows.states[TENANT, ROW] = Rows.state(2, moving=True)
            hub.changed(ACME, "row", ROW)
            await until(lambda: first.outbox["state", f"row:{ROW}"]["seq"] == 2)
            del rows.states[TENANT, ROW]
            await until(lambda: list(first.outbox) == [("gone", f"row:{ROW}")])
            before = len(rows.reads)
            await asyncio.sleep(0.2)  # many times `OFTEN`
            assert len(rows.reads) == before
            release.set()
            await joining

    asyncio.run(scenario())


def test_the_pace_leaves_half_of_the_tenants_requests() -> None:
    assert [pace(crowd) for crowd in (1, 5, 40, 200)] == [2, 2, 10, 48]
    for crowd in range(1, 1000):
        assert crowd * 12 * 60 / pace(crowd) <= 6000 / 2 or pace(crowd) == 2
