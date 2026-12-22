"""Idempotency-Key (09-api-design §3.4) as the API role on a migrated throwaway database of the local stack: a
create runs once per key, its key commits with it, and keys never cross tenants or users. Run `make up` first,
then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import pytest
from fastapi import Depends, FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from starlette.responses import JSONResponse, Response

from horizon.core.database import create_database_engine
from horizon.core.db_roles import OWNER
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import IdempotentResponseTooLarge
from horizon.core.http.idempotency import IdempotentRequest, idempotency
from horizon.core.http.identity import Identity, RequestIdentity
from horizon.core.http.problems import install_problem_handlers
from horizon.core.provisioning import provisioning_transaction
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.infrastructure.tenants_table import insert_tenant

pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[object]]
idempotency_dep = Depends(idempotency)


@dataclass
class Counter:
    created: list[str] = field(default_factory=list)
    delay: float = 0.0
    fail_next: bool = False
    big: bool = False
    status: int = 201


def build(work: UnitOfWork, counter: Counter) -> FastAPI:
    app = FastAPI()
    app.state.rate_limiter = None
    install_problem_handlers(app)

    @app.middleware("http")
    async def fake_auth(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        tenant = request.headers.get("x-test-tenant")
        if tenant:
            user = request.headers.get("x-test-user", "user-1")
            request.state.identity = RequestIdentity(TenantContext(uuid.UUID(tenant)), user)
        return await call_next(request)

    router = api_router()

    @router.post("/orders", status_code=201)
    async def create_order(request: Request, identity: Identity, idem: IdempotentRequest = idempotency_dep) -> Response:
        body = await request.json()

        async def create() -> Response:
            if counter.delay:
                await asyncio.sleep(counter.delay)
            if counter.fail_next:
                counter.fail_next = False
                raise RuntimeError("the create failed")
            order = f"ord-{len(counter.created) + 1}"
            counter.created.append(order)
            payload = {"id": order, "note": body.get("note"), "pad": "x" * (70_000 if counter.big else 0)}
            return JSONResponse(payload, status_code=counter.status, headers={"Location": f"/v1/orders/{order}"})

        async with work.transaction(identity.tenant) as connection:
            return await idem.respond(connection, create)

    app.include_router(router)
    return app


@asynccontextmanager
async def client(counter: Counter) -> AsyncIterator[AsyncClient]:
    engine = create_database_engine(load_settings())
    try:
        app = build(UnitOfWork(engine), counter)
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            yield http
    finally:
        await engine.dispose()


def caller(tenant: uuid.UUID, key: str | None = "key-1", user: str = "user-1") -> dict[str, str]:
    headers = {"x-test-tenant": str(tenant), "x-test-user": user}
    return headers | ({"Idempotency-Key": key} if key else {})


TENANT, OTHER = uuid.uuid4(), uuid.uuid4()


@pytest.fixture(autouse=True)
def _tenant_rows(migrated: str) -> None:
    """The callers' tenants. A tenant's first key also writes its `core.due_work` row, which references the tenant."""

    async def insert() -> None:
        engine = create_database_engine(load_settings())
        try:
            for number, tenant in enumerate((TENANT, OTHER)):
                async with provisioning_transaction(UnitOfWork(engine), tenant) as connection:
                    await insert_tenant(connection, tenant, f"tenant-{number}", "Synthetic")
        finally:
            await engine.dispose()

    asyncio.run(insert())


def test_a_retry_replays_the_first_response(migrated: str) -> None:
    counter = Counter()

    async def scenario() -> list[object]:
        async with client(counter) as http:
            first = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            again = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            return [first, again]

    first, again = asyncio.run(scenario())
    assert counter.created == ["ord-1"]
    assert (again.status_code, again.json(), again.headers["location"]) == (201, first.json(), "/v1/orders/ord-1")
    assert again.headers["idempotent-replayed"] == "true" and "idempotent-replayed" not in first.headers


def test_the_same_key_with_another_body_or_user_is_refused(migrated: str) -> None:
    counter = Counter()

    async def scenario() -> list[object]:
        async with client(counter) as http:
            await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            other_body = await http.post("/v1/orders", json={"note": "b"}, headers=caller(TENANT))
            other_user = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT, user="user-2"))
            return [other_body, other_user]

    for response in asyncio.run(scenario()):
        assert (response.status_code, response.json()["code"]) == (422, "idempotency_key_reused")
    assert counter.created == ["ord-1"]


def test_keys_are_per_tenant(migrated: str) -> None:
    counter = Counter()

    async def scenario() -> list[object]:
        async with client(counter) as http:
            mine = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            theirs = await http.post("/v1/orders", json={"note": "a"}, headers=caller(OTHER))
            return [mine, theirs]

    mine, theirs = asyncio.run(scenario())
    assert counter.created == ["ord-1", "ord-2"]  # the other tenant's same key is its own key
    assert "idempotent-replayed" not in theirs.headers


def test_concurrent_duplicates_create_once(migrated: str) -> None:
    counter = Counter(delay=0.3)

    async def scenario() -> list[object]:
        async with client(counter) as http:
            return list(
                await asyncio.gather(
                    *(http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT)) for _ in range(5))
                )
            )

    responses = asyncio.run(scenario())
    assert counter.created == ["ord-1"]
    assert {r.status_code for r in responses} == {201}
    assert {r.json()["id"] for r in responses} == {"ord-1"}
    assert sum(r.headers.get("idempotent-replayed") == "true" for r in responses) == 4


def test_a_failed_create_leaves_no_key(migrated: str) -> None:
    counter = Counter(fail_next=True)

    async def scenario() -> list[object]:
        async with client(counter) as http:
            failed = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            retried = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            return [failed, retried]

    failed, retried = asyncio.run(scenario())
    assert failed.status_code == 500
    assert (retried.status_code, counter.created) == (201, ["ord-1"])
    assert "idempotent-replayed" not in retried.headers


def test_without_a_key_each_post_runs(migrated: str) -> None:
    counter = Counter()

    async def scenario() -> None:
        async with client(counter) as http:
            for _ in range(2):
                await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT, key=None))

    asyncio.run(scenario())
    assert counter.created == ["ord-1", "ord-2"]


@pytest.mark.parametrize("key", ["", "with space", "del\x7f", "x" * 256])
def test_a_malformed_key_is_refused(migrated: str, key: str) -> None:
    counter = Counter()

    async def scenario() -> object:
        async with client(counter) as http:
            headers = caller(TENANT, key=None) | {"Idempotency-Key": key}
            return await http.post("/v1/orders", json={"note": "a"}, headers=headers)

    response = asyncio.run(scenario())
    assert (response.status_code, response.json()["code"]) == (400, "invalid_idempotency_key")  # type: ignore[attr-defined]
    assert counter.created == []


def test_an_expired_key_runs_again(migrated: str, connect: Connect) -> None:
    counter = Counter()

    async def age_keys() -> None:
        connection = await connect(OWNER, migrated)
        try:
            await connection.execute(f"SET app.tenant_id = '{TENANT}'")  # type: ignore[attr-defined]
            await connection.execute(  # type: ignore[attr-defined]
                "UPDATE platform.idempotency_keys SET created_at = now() - interval '25 hours'"
            )
        finally:
            await connection.close()  # type: ignore[attr-defined]

    async def scenario() -> object:
        async with client(counter) as http:
            await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            await age_keys()
            return await http.post("/v1/orders", json={"note": "b"}, headers=caller(TENANT))

    response = asyncio.run(scenario())
    assert counter.created == ["ord-1", "ord-2"]
    assert response.json()["note"] == "b"  # type: ignore[attr-defined]


def test_a_response_too_large_to_store_fails_the_create(migrated: str) -> None:
    counter = Counter(big=True)

    async def scenario() -> object:
        async with client(counter) as http:
            return await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))

    response = asyncio.run(scenario())
    assert response.status_code == 500  # type: ignore[attr-defined]
    assert response.json()["code"] == IdempotentResponseTooLarge.code  # type: ignore[attr-defined]


def test_the_api_role_sees_only_its_tenants_keys(migrated: str) -> None:
    async def scenario() -> int:
        counter = Counter()
        async with client(counter) as http:
            await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
        engine = create_database_engine(load_settings())
        try:
            async with UnitOfWork(engine).transaction(TenantContext(uuid.uuid4())) as connection:
                return (await connection.execute(text("SELECT count(*) FROM platform.idempotency_keys"))).scalar_one()
        finally:
            await engine.dispose()

    assert asyncio.run(scenario()) == 0


def test_stored_headers_are_only_content_type_and_location(migrated: str, connect: Connect) -> None:
    async def scenario() -> dict[str, str]:
        async with client(Counter()) as http:
            await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
        connection = await connect(OWNER, migrated)
        try:
            await connection.execute(f"SET app.tenant_id = '{TENANT}'")  # type: ignore[attr-defined]
            stored = await connection.fetchval("SELECT response_headers FROM platform.idempotency_keys")  # type: ignore[attr-defined]
            return dict(json.loads(stored))
        finally:
            await connection.close()  # type: ignore[attr-defined]

    assert set(asyncio.run(scenario())) == {"content-type", "location"}


def test_a_create_still_running_answers_in_use(migrated: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from horizon.core.http import idempotency as module

    monkeypatch.setattr(module, "LOCK_WAIT", module.timedelta(milliseconds=200))
    counter = Counter(delay=1.0)

    async def scenario() -> list[object]:
        async with client(counter) as http:
            first = asyncio.create_task(http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT)))
            await asyncio.sleep(0.2)
            duplicate = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            return [await first, duplicate]

    first, duplicate = asyncio.run(scenario())
    assert first.status_code == 201  # type: ignore[attr-defined]
    assert (duplicate.status_code, duplicate.json()["code"]) == (409, "idempotency_key_in_use")  # type: ignore[attr-defined]
    assert counter.created == ["ord-1"]


def test_a_fault_answer_is_not_kept(migrated: str) -> None:
    counter = Counter(status=503)

    async def scenario() -> list[object]:
        async with client(counter) as http:
            fault = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            counter.status = 201
            retried = await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT))
            return [fault, retried]

    fault, retried = asyncio.run(scenario())
    assert (fault.status_code, retried.status_code) == (503, 201)  # type: ignore[attr-defined]
    assert counter.created == ["ord-1", "ord-2"]  # the retry ran: the 503 was not replayed


def test_a_client_answer_is_replayed(migrated: str) -> None:
    counter = Counter(status=409)

    async def scenario() -> list[object]:
        async with client(counter) as http:
            return [await http.post("/v1/orders", json={"note": "a"}, headers=caller(TENANT)) for _ in range(2)]

    first, again = asyncio.run(scenario())
    assert (first.status_code, again.status_code) == (409, 409)  # type: ignore[attr-defined]
    assert counter.created == ["ord-1"]


def test_another_content_type_is_another_request(migrated: str) -> None:
    counter = Counter()

    async def scenario() -> object:
        async with client(counter) as http:
            body = b'{"note": "a"}'
            await http.post("/v1/orders", content=body, headers=caller(TENANT) | {"content-type": "application/json"})
            return await http.post(
                "/v1/orders", content=body, headers=caller(TENANT) | {"content-type": "application/json; charset=x"}
            )

    response = asyncio.run(scenario())
    assert response.json()["code"] == "idempotency_key_reused"  # type: ignore[attr-defined]


def test_a_job_key_follows_the_idempotency_key() -> None:
    identity = RequestIdentity(TenantContext(OTHER), "user-1")
    one = IdempotentRequest(identity=identity, key="k-1", request_hash=b"x" * 32)

    assert one.workflow_key == IdempotentRequest(identity=identity, key="k-1", request_hash=b"y" * 32).workflow_key
    assert one.workflow_key != IdempotentRequest(identity=identity, key="k-2", request_hash=b"x" * 32).workflow_key
    assert IdempotentRequest(identity=identity, key=None, request_hash=b"x" * 32).workflow_key is None
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,128}", one.workflow_key or "")  # a valid workflow key
