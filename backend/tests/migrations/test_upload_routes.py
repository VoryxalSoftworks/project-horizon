"""The upload flow over HTTP (issue #188), on a migrated throwaway database and the local stack's MinIO,
Keycloak and Temporal, with an in-process ingest worker.

The app is the real one (`create_app` and its lifespan). Only the identity is stood in for: a middleware sets
the request's identity from test headers, which is how tests that do not exercise tokens call `/v1` routes
(`horizon.core.http.identity`); tokens themselves are covered by test_keycloak_login.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from starlette.types import ASGIApp, Receive, Scope, Send
from temporalio.client import Client
from temporalio.worker import Worker
from test_ingestion import SD2_MAPPING, grants, http_put, new_tenant, runtime

from horizon.core.canonical.contracts import Grain
from horizon.core.db_roles import WORKER
from horizon.core.http.identity import RequestIdentity
from horizon.core.http.resources import Workflows
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantWorkflows, workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.entrypoints.api import create_app
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.http import router as ingestion_router
from horizon.modules.ingestion.workflows.uploads import INSPECT_KIND

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

CSV = "text/csv"
WRITER = ("planning-admin",)
VIEWER = ("viewer",)
SENTINEL = "SENTINEL-4711-VALUE"


class HeaderIdentity:
    """Sets the caller from `x-test-tenant` and `x-test-roles` (comma-separated); tests only."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            tenant = headers.get(b"x-test-tenant")
            if tenant is not None:
                roles = frozenset(filter(None, headers.get(b"x-test-roles", b"").decode().split(",")))
                identity = RequestIdentity(TenantContext(uuid.UUID(tenant.decode())), "user-1", roles)
                scope.setdefault("state", {})["identity"] = identity
        await self.app(scope, receive, send)


@dataclass(frozen=True)
class Api:
    http: httpx.AsyncClient
    app: Any
    client: Client
    queue: str  # this run's ingest task queue

    def caller(self, context: TenantContext, roles: tuple[str, ...] = WRITER) -> dict[str, str]:
        return {"x-test-tenant": str(context.tenant_id), "x-test-roles": ",".join(roles)}


@dataclass
class _Resources:
    unit_of_work: Any
    storage: Any


def with_api(scenario: Callable[[Api], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """The real app, started with its lifespan, and an ingest worker for its task queue.

    Each call gets a task queue of its own, and the app starts its workflows there: another run against the same
    Temporal server has its own throwaway database, so its worker must never take this run's uploads (#249).
    """
    queue = f"test-ingest-{uuid.uuid4().hex[:8]}"

    def starter(workflows: Workflows) -> ingestion.TemporalStarter:
        return ingestion.TemporalStarter(workflows.client, workflows.grants, task_queue=queue)

    async def run() -> Any:  # noqa: ANN401
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        # `_starter` is the test seam for the app's starter: a helper that builds the app without this override
        # puts its workflows on the shared `horizon-ingest` queue, where another run's worker takes them.
        app.dependency_overrides[ingestion_router._starter] = starter
        client = await connect(load_settings())
        async with runtime(WORKER) as (work, storage):
            activities = ingestion.worker_activities(_Resources(work, storage))
            async with (
                app.router.lifespan_context(app),  # first: the worker's sandbox then finds the API's imports done
                Worker(
                    client,
                    task_queue=queue,
                    workflows=list(ingestion.WORKFLOWS),
                    activities=list(activities),
                    interceptors=[TenantGrantInterceptor(grants())],
                ),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
            ):
                return await scenario(Api(http, app, client, queue))

    return asyncio.run(run())


async def until(
    read: Callable[[], Awaitable[dict[str, Any]]], done: Callable[[dict[str, Any]], bool]
) -> dict[str, Any]:
    deadline = time.monotonic() + 60
    while True:
        body = await read()
        if done(body) or time.monotonic() > deadline:
            return body
        await asyncio.sleep(0.2)


async def uploaded(api: Api, context: TenantContext, body: bytes) -> dict[str, Any]:
    """Ask for a URL, PUT the file, complete, and wait for the inspection."""
    ticket = await api.http.post(
        "/v1/uploads",
        json={"filename": "vendas.csv", "content_type": CSV, "size": len(body)},
        headers=api.caller(context),
    )
    assert ticket.status_code == 201, ticket.text
    out = ticket.json()
    assert ticket.headers["location"] == f"/v1/uploads/{out['upload_id']}"
    assert await asyncio.to_thread(http_put, out["url"], body, out["headers"]) == 200
    completed = await api.http.post(f"/v1/uploads/{out['upload_id']}:complete", headers=api.caller(context))
    assert completed.status_code == 202, completed.text

    async def read() -> dict[str, Any]:
        return (await api.http.get(f"/v1/uploads/{out['upload_id']}", headers=api.caller(context))).json()  # type: ignore[no-any-return]

    return await until(read, lambda upload: upload["status"] != "awaiting_file")


def mapping_body(mapping: ingestion.ColumnMapping) -> dict[str, Any]:
    return {
        "columns": dict(mapping.columns),
        "constants": dict(mapping.constants),
        "options": mapping.options.as_dict(),
        **({} if mapping.grain is None else {"grain": mapping.as_dict()["grain"]}),
    }


async def ingested(
    api: Api, context: TenantContext, upload_id: str, mapping: ingestion.ColumnMapping
) -> dict[str, Any]:
    saved = await api.http.put(
        f"/v1/uploads/{upload_id}/mappings/{mapping.dataset}", json=mapping_body(mapping), headers=api.caller(context)
    )
    assert saved.status_code == 200, saved.text
    started = await api.http.post(
        f"/v1/uploads/{upload_id}:ingest", json={"dataset": mapping.dataset}, headers=api.caller(context)
    )
    assert started.status_code == 202, started.text

    async def read() -> dict[str, Any]:
        response = await api.http.get(f"/v1/batches/{started.json()['id']}", headers=api.caller(context))
        return response.json()  # type: ignore[no-any-return]

    commits = mapping.dataset in ("demand_history", "inventory_snapshot", "items", "locations", "customers", "channels")
    passing = ("staging", "staged", *(["validated"] if commits else []))
    return await until(read, lambda batch: batch["status"] not in passing)


def test_a_file_goes_from_upload_to_a_validated_batch_over_http(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, sd2)
        batch = await ingested(api, acme, upload["id"], SD2_MAPPING)
        mapping = await api.http.get(f"/v1/uploads/{upload['id']}/mappings/demand_history", headers=api.caller(acme))
        return upload, batch, mapping.json()

    upload, batch, mapping = with_api(scenario)
    assert upload["status"] == "inspected" and upload["rejection"] is None
    assert upload["header"][:2] == ["D2_FILIAL", "D2_COD"] or "D2_COD" in upload["header"]
    assert batch["status"] == "committed" and batch["rows"] == sd2.count(b"\n") - 1 and batch["problems"] == []
    assert mapping["version"] == 1 and mapping["columns"] == dict(SD2_MAPPING.columns)


def test_another_tenant_finds_none_of_the_uploads_mappings_or_batches(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> list[tuple[str, int, str]]:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        upload = await uploaded(api, acme, sd2)
        batch = await ingested(api, acme, upload["id"], SD2_MAPPING)
        them = api.caller(other)
        requests = [
            ("GET upload", api.http.get(f"/v1/uploads/{upload['id']}", headers=them)),
            ("complete", api.http.post(f"/v1/uploads/{upload['id']}:complete", headers=them)),
            ("GET mapping", api.http.get(f"/v1/uploads/{upload['id']}/mappings/demand_history", headers=them)),
            (
                "PUT mapping",
                api.http.put(
                    f"/v1/uploads/{upload['id']}/mappings/demand_history",
                    json=mapping_body(SD2_MAPPING),
                    headers=them,
                ),
            ),
            (
                "ingest",
                api.http.post(f"/v1/uploads/{upload['id']}:ingest", json={"dataset": "demand_history"}, headers=them),
            ),
            ("GET batch", api.http.get(f"/v1/batches/{batch['id']}", headers=them)),
        ]
        return [(name, (r := await call).status_code, r.json()["code"]) for name, call in requests]

    results = with_api(scenario)
    assert results == [
        ("GET upload", 404, "upload_not_found"),
        ("complete", 404, "upload_not_found"),
        ("GET mapping", 404, "upload_not_found"),
        ("PUT mapping", 404, "upload_not_found"),
        ("ingest", 404, "upload_not_found"),
        ("GET batch", 404, "batch_not_found"),
    ]


def test_writing_needs_an_admin_role_and_reading_any_role(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> tuple[list[int], list[int], list[int]]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, sd2)
        batch = await ingested(api, acme, upload["id"], SD2_MAPPING)

        def writes(headers: dict[str, str]) -> list[Awaitable[httpx.Response]]:
            return [
                api.http.post(
                    "/v1/uploads", json={"filename": "a.csv", "content_type": CSV, "size": 10}, headers=headers
                ),
                api.http.post(f"/v1/uploads/{upload['id']}:complete", headers=headers),
                api.http.put(
                    f"/v1/uploads/{upload['id']}/mappings/demand_history",
                    json=mapping_body(SD2_MAPPING),
                    headers=headers,
                ),
                api.http.post(
                    f"/v1/uploads/{upload['id']}:ingest", json={"dataset": "demand_history"}, headers=headers
                ),
            ]

        def reads(headers: dict[str, str]) -> list[Awaitable[httpx.Response]]:
            return [
                api.http.get(f"/v1/uploads/{upload['id']}", headers=headers),
                api.http.get(f"/v1/uploads/{upload['id']}/mappings/demand_history", headers=headers),
                api.http.get(f"/v1/batches/{batch['id']}", headers=headers),
            ]

        viewer_writes = [(await call).status_code for call in writes(api.caller(acme, VIEWER))]
        viewer_reads = [(await call).status_code for call in reads(api.caller(acme, VIEWER))]
        roleless = [(await call).status_code for call in [*writes(api.caller(acme, ())), *reads(api.caller(acme, ()))]]
        return viewer_writes, viewer_reads, roleless

    viewer_writes, viewer_reads, roleless = with_api(scenario)
    assert viewer_writes == [403] * 4
    assert viewer_reads == [200] * 3
    assert roleless == [403] * 7


def test_a_repeated_upload_request_with_the_same_key_gets_the_same_upload(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> list[httpx.Response]:
        acme = await new_tenant(tenants, "acme")
        headers = {**api.caller(acme), "Idempotency-Key": "upload-1"}
        body = {"filename": "a.csv", "content_type": CSV, "size": 10}
        return [await api.http.post("/v1/uploads", json=body, headers=headers) for _ in range(2)]

    first, second = with_api(scenario)
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json() and second.headers["idempotent-replayed"] == "true"
    assert second.headers["location"] == first.headers["location"]


def test_ingestion_errors_are_problems_with_their_codes(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> list[tuple[int, str]]:
        acme = await new_tenant(tenants, "acme")
        me = api.caller(acme)
        waiting = (
            await api.http.post("/v1/uploads", json={"filename": "a.csv", "content_type": CSV, "size": 10}, headers=me)
        ).json()
        upload = await uploaded(api, acme, sd2)
        wrong = {"columns": {"item_code": "NOT_A_COLUMN"}, "constants": {}}
        no_grain = {key: value for key, value in mapping_body(SD2_MAPPING).items() if key != "grain"}
        calls = [
            api.http.get(f"/v1/uploads/{uuid.uuid4()}", headers=me),
            api.http.post(
                "/v1/uploads", json={"filename": "a.pdf", "content_type": "application/pdf", "size": 10}, headers=me
            ),
            api.http.post(f"/v1/uploads/{waiting['upload_id']}:ingest", json={"dataset": "demand_history"}, headers=me),
            api.http.put(f"/v1/uploads/{upload['id']}/mappings/demand_history", json=wrong, headers=me),
            api.http.put(f"/v1/uploads/{upload['id']}/mappings/demand_history", json=no_grain, headers=me),
            api.http.get(f"/v1/uploads/{upload['id']}/mappings/demand_history", headers=me),
            api.http.post(f"/v1/uploads/{upload['id']}:ingest", json={"dataset": "no_such"}, headers=me),
        ]
        responses = [await call for call in calls]
        assert all(r.headers["content-type"] == "application/problem+json" for r in responses)
        return [(r.status_code, r.json()["code"]) for r in responses]

    assert with_api(scenario) == [
        (404, "upload_not_found"),
        (422, "unsupported_file"),
        (409, "upload_not_ready"),
        (422, "invalid_mapping"),
        (422, "invalid_grain"),
        (404, "mapping_not_found"),
        (422, "invalid_mapping"),
    ]


def test_no_value_from_the_file_reaches_a_response_or_a_log(
    migrated: str, tenants: list[TenantContext], caplog: pytest.LogCaptureFixture
) -> None:
    file = f"Produto,Semana,Quantidade\nSKU1,2026-01-05,{SENTINEL}\nSKU2,2026-01-05,3\n".encode()
    mapping = ingestion.ColumnMapping(
        dataset="demand_history",
        columns={"item_code": "Produto", "period_start": "Semana", "quantity": "Quantidade"},
        constants={"observation_state": "observed"},
        grain=Grain(frozenset({"item_code"}), "week"),
    )

    async def scenario(api: Api) -> tuple[dict[str, Any], list[str]]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, file)
        batch = await ingested(api, acme, upload["id"], mapping)
        bodies = [json.dumps(upload), json.dumps(batch)]
        for path in (f"/v1/uploads/{upload['id']}", f"/v1/batches/{batch['id']}"):
            bodies.append((await api.http.get(path, headers=api.caller(acme))).text)
        return batch, bodies

    with caplog.at_level(logging.DEBUG):
        batch, bodies = with_api(scenario)
    assert batch["status"] == "failed"
    assert batch["problems"] == [{"rule": "type", "column": "quantity", "reason": None, "rows": 1, "first_rows": [0]}]
    assert not any(SENTINEL in body for body in bodies)
    assert SENTINEL not in caplog.text


def test_without_temporal_starting_work_is_unavailable_and_reading_still_works(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, sd2)
        unreachable = await connect(load_settings().model_copy(update={"temporal_address": "127.0.0.1:1"}), lazy=True)
        api.app.state.tenant_workflows = TenantWorkflows(unreachable, grants())  # Temporal is down
        fresh = await api.http.post(
            "/v1/uploads", json={"filename": "b.csv", "content_type": CSV, "size": 10}, headers=api.caller(acme)
        )  # awaiting its file, so completing it starts the inspection
        down = await api.http.post(f"/v1/uploads/{fresh.json()['upload_id']}:complete", headers=api.caller(acme))
        assert (down.status_code, down.json()["code"]) == (503, "workflows_unavailable")
        api.app.state.tenant_workflows = None  # a deployment without Temporal or the grant key
        complete = await api.http.post(f"/v1/uploads/{upload['id']}:complete", headers=api.caller(acme))
        ingest = await api.http.post(
            f"/v1/uploads/{upload['id']}:ingest", json={"dataset": "demand_history"}, headers=api.caller(acme)
        )
        read = await api.http.get(f"/v1/uploads/{upload['id']}", headers=api.caller(acme))
        return complete, ingest, read

    complete, ingest, read = with_api(scenario)
    assert (complete.status_code, complete.json()["code"]) == (503, "workflows_unavailable")
    assert (ingest.status_code, ingest.json()["code"]) == (503, "workflows_unavailable")
    assert read.status_code == 200


def test_saving_the_same_mapping_again_makes_no_version(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> list[httpx.Response]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, sd2)
        path = f"/v1/uploads/{upload['id']}/mappings/demand_history"
        same, other = mapping_body(SD2_MAPPING), mapping_body(SD2_MAPPING)
        other["columns"] = {**other["columns"], "value": "D2_PRCVEN"}
        huge = {**same, "constants": {f"c{n}": "x" for n in range(65)}}
        return [await api.http.put(path, json=body, headers=api.caller(acme)) for body in (same, same, other, huge)]

    first, again, changed, huge = with_api(scenario)
    assert (first.json()["version"], again.json()["version"], changed.json()["version"]) == (1, 1, 2)
    assert again.json() == first.json()  # a retried PUT is the same PUT
    assert (huge.status_code, huge.json()["code"]) == (422, "validation_failed")


def test_each_run_starts_uploads_on_a_task_queue_of_its_own(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    """Issue #249: two test runs against one stack each use their own queue, so neither takes the other's work."""

    def run(slug: str) -> tuple[str, str]:
        async def scenario(api: Api) -> tuple[str, str]:
            tenant = await new_tenant(tenants, slug)
            upload = await uploaded(api, tenant, sd2)
            assert upload["status"] == "inspected", upload
            handle = api.client.get_workflow_handle(workflow_id(str(tenant.tenant_id), INSPECT_KIND, upload["id"]))
            return (await handle.describe()).task_queue, api.queue

        return with_api(scenario)  # type: ignore[no-any-return]

    first, first_worker = run("acme")
    second, second_worker = run("globex")
    assert first == first_worker and second == second_worker
    assert ingestion.INGEST_TASK_QUEUE not in {first, second} and first != second
