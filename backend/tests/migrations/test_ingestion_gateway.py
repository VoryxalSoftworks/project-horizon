"""The ingestion gateway end to end (issue #103): agent certificates, the `ingest_rt` role, the upload flow and the
tenant's quotas, on a migrated throwaway database and the local stack's MinIO and Temporal, with an in-process
ingest worker. The gateway app is the real one (`horizon_gateway.app.create_app` and its lifespan); certificates
come from a test agent CA, forwarded in the header the edge would set.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import asyncpg
import httpx
import pytest
from agent_certs import TestCA, fingerprint, forwarded
from cryptography import x509
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import Worker
from test_ingestion import SD2_MAPPING, grants, http_put, new_tenant, runtime
from test_upload_routes import until

from horizon.core.db_roles import API, INGEST, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.platform.key_service import DataKey, KeyServiceError
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.modules.audit import api as audit
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.workflows.uploads import INSPECT_KIND, STAGE_KIND
from horizon_gateway.app import create_app

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

CSV = "text/csv"
OPERATOR = audit.Actor.operator("tests")
Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]


@pytest.fixture(scope="module")
def agent_ca() -> TestCA:
    return TestCA.new()


@dataclass(frozen=True)
class Gateway:
    http: httpx.AsyncClient
    ca: TestCA
    header: str

    def as_agent(self, certificate: x509.Certificate) -> dict[str, str]:
        return {self.header: forwarded(certificate)}


@dataclass
class _Resources:
    unit_of_work: Any
    storage: Any
    clickhouse: Any = None
    identities: Any = None


@asynccontextmanager
async def ingest_worker() -> AsyncIterator[None]:
    """An ingest worker for the gateway's queue."""
    client = await connect(load_settings())
    async with runtime(WORKER) as (work, storage):
        async with Worker(
            client,
            task_queue=ingestion.INGEST_TASK_QUEUE,
            workflows=list(ingestion.WORKFLOWS),
            activities=list(ingestion.worker_activities(_Resources(work, storage))),
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
        ):
            yield


@asynccontextmanager
async def running_gateway(ca: TestCA, **settings: Any) -> AsyncIterator[Gateway]:  # noqa: ANN401
    """The real gateway with the test CA, started with its lifespan, and no worker."""
    configured = load_settings(local_database_role=INGEST).model_copy(update={"gateway_agent_ca": ca.pem, **settings})
    app = create_app(configured)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as http,
    ):
        yield Gateway(http, ca, configured.gateway_client_cert_header)


def with_gateway(ca: TestCA, scenario: Callable[[Gateway], Awaitable[Any]], **settings: Any) -> Any:  # noqa: ANN401
    """The real gateway and an ingest worker for its queue."""

    async def run() -> Any:  # noqa: ANN401
        async with running_gateway(ca, **settings) as gateway, ingest_worker():
            return await scenario(gateway)

    return asyncio.run(run())


async def enrolled(ca: TestCA, context: TenantContext, name: str = "plant 1") -> x509.Certificate:
    """An agent recorded with a certificate the CA signed, as enrolment (#34) will do."""
    agent_id = uuid.uuid4()
    certificate = ca.issue(context.tenant_id, agent_id)
    async with runtime(INGEST) as (work, _):
        await ingestion.register_agent(
            work, context, name=name, certificate_sha256=fingerprint(certificate), actor=OPERATOR, agent_id=agent_id
        )
    return certificate


async def ask_upload(
    gateway: Gateway, certificate: x509.Certificate, size: int, content_type: str = CSV
) -> httpx.Response:
    body = {"filename": "sd2.csv", "content_type": content_type, "size": size}
    return await gateway.http.post("/agent/v1/uploads", json=body, headers=gateway.as_agent(certificate))


async def sent(gateway: Gateway, certificate: x509.Certificate, body: bytes, content_type: str = CSV) -> dict[str, Any]:
    """Ask for a URL, PUT the file, complete, and wait for the inspection."""
    ticket = await ask_upload(gateway, certificate, len(body), content_type)
    assert ticket.status_code == 201, ticket.text
    out = ticket.json()
    assert await asyncio.to_thread(http_put, out["url"], body, out["headers"]) == 200
    headers = gateway.as_agent(certificate)
    completed = await gateway.http.post(f"/agent/v1/uploads/{out['upload_id']}:complete", headers=headers)
    assert completed.status_code == 202, completed.text

    async def read() -> dict[str, Any]:
        return (await gateway.http.get(f"/agent/v1/uploads/{out['upload_id']}", headers=headers)).json()  # type: ignore[no-any-return]

    return await until(read, lambda upload: upload["status"] != "awaiting_file")


def test_an_agents_file_goes_from_upload_to_a_committed_batch(
    migrated: str,
    sd2: bytes,
    tenants: list[TenantContext],
    agent_ca: TestCA,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario(gateway: Gateway) -> tuple[dict[str, Any], dict[str, Any], list[audit.Event], str]:
        # The app replaces the root logger's handlers, caplog's too.
        monkeypatch.setattr(logging.getLogger("horizon.workflows.grants"), "handlers", [caplog.handler])
        acme = await new_tenant(tenants, "acme")
        certificate = await enrolled(agent_ca, acme)
        upload = await sent(gateway, certificate, sd2)
        async with runtime(API) as (work, _):  # the tenant's admin maps the columns once, in the app
            await ingestion.save_mapping(work, acme, uuid.UUID(upload["id"]), SD2_MAPPING, actor=OPERATOR)
        headers = gateway.as_agent(certificate)
        started = await gateway.http.post(
            f"/agent/v1/uploads/{upload['id']}:ingest", json={"dataset": "demand_history"}, headers=headers
        )
        assert started.status_code == 202, started.text

        async def read() -> dict[str, Any]:
            return (await gateway.http.get(f"/agent/v1/batches/{started.json()['id']}", headers=headers)).json()  # type: ignore[no-any-return]

        batch = await until(read, lambda b: b["status"] not in ("staging", "staged", "validated"))
        beat = await gateway.http.post("/agent/v1/heartbeat", json={"version": "1.2.3"}, headers=headers)
        assert beat.status_code == 204
        async with runtime(API) as (work, _):
            events, _cursor = await audit.list_events(work, acme, audit.EventFilter(), PageParams(100, None))
        agent_id = x509_agent(certificate)
        return upload, batch, events, agent_id

    upload, batch, events, agent_id = with_gateway(agent_ca, scenario)

    assert "the started run was not recorded" not in caplog.text  # the gateway's role may record its starts
    assert upload["status"] == "inspected" and upload["rejection"] is None
    assert batch["status"] == "committed" and batch["rows"] == sd2.count(b"\n") - 1 and batch["problems"] == 0
    by_agent = {(e.action, e.actor_type.value) for e in events if e.actor_id == agent_id}
    assert by_agent == {("upload.requested", "agent"), ("batch.created", "agent")}


def test_the_gateway_starts_workflows_without_opening_a_data_key(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On AWS the gateway's role may make data keys and unwrap none (08 §6). No worker runs here: a worker unwraps."""
    sealed: list[str] = []
    make = LocalKeyService.generate_data_key

    async def generate(self: LocalKeyService, key_ref: str) -> DataKey:
        sealed.append(key_ref)
        return await make(self, key_ref)

    async def refuse(_self: LocalKeyService, _key_ref: str, _wrapped: bytes) -> bytes:
        raise KeyServiceError("AccessDeniedException")

    async def scenario() -> tuple[TenantContext, list[int], list[ingestion.Run]]:
        acme = await new_tenant(tenants, "acme")
        certificate = await enrolled(agent_ca, acme)
        monkeypatch.setattr(LocalKeyService, "generate_data_key", generate)
        monkeypatch.setattr(LocalKeyService, "decrypt_data_key", refuse)
        settings = load_settings(local_database_role=INGEST).model_copy(update={"gateway_agent_ca": agent_ca.pem})
        app = create_app(settings)
        temporal = await connect(load_settings())
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as http,
        ):
            gateway = Gateway(http, agent_ca, settings.gateway_client_cert_header)
            ticket = await ask_upload(gateway, certificate, 10)
            assert ticket.status_code == 201, ticket.text
            upload_id = ticket.json()["upload_id"]

            async def complete() -> int:
                path = f"/agent/v1/uploads/{upload_id}:complete"
                return (await http.post(path, headers=gateway.as_agent(certificate))).status_code

            answers = [await complete(), await complete()]  # the second finds the first one's workflow running

            started, upload = app.state.tenant_workflows, uuid.UUID(upload_id)
            starter = ingestion.TemporalStarter(started.client, started.grants, started.runs)
            await temporal.get_workflow_handle(workflow_id(str(acme.tenant_id), INSPECT_KIND, upload_id)).terminate()
            again = [await starter.start_inspection(acme, upload, attempt) for attempt in (1, 2)]
            batch = uuid.uuid4()
            staging = [await starter.start_staging(acme, upload, batch, 1) for _ in range(2)]
        return acme, answers, [*again, *staging]

    acme, answers, runs = asyncio.run(scenario())

    assert answers == [202, 202]
    assert runs == [ingestion.Run.ENDED, ingestion.Run.STARTED, ingestion.Run.STARTED, ingestion.Run.RUNNING]
    assert set(sealed) == {f"local-tenant-{acme.tenant_id}"}


async def _end(client: Client, context: TenantContext, kind: str, key: str) -> None:
    """End the workflow without a result, as running out of retries does."""
    await client.get_workflow_handle(workflow_id(str(context.tenant_id), kind, key)).terminate()


async def _started(client: Client, context: TenantContext, kind: str, key: str) -> bool:
    try:
        await client.get_workflow_handle(workflow_id(str(context.tenant_id), kind, key)).describe()
    except RPCError as exc:
        if exc.status is RPCStatusCode.NOT_FOUND:
            return False
        raise
    return True


async def _ask_twice_at_once(
    gateway: Gateway, path: str, headers: dict[str, str], body: dict[str, str] | None = None
) -> list[httpx.Response]:
    return list(await asyncio.gather(*(gateway.http.post(path, json=body, headers=headers) for _ in range(2))))


def test_an_agent_resumes_an_inspection_that_ended_without_a_result(
    migrated: str, sd2: bytes, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario() -> tuple[list[httpx.Response], dict[str, Any], int, bool]:
        acme = await new_tenant(tenants, "acme")
        certificate = await enrolled(agent_ca, acme)
        client = await connect(load_settings())
        async with running_gateway(agent_ca) as gateway:
            headers = gateway.as_agent(certificate)
            ticket = (await ask_upload(gateway, certificate, len(sd2))).json()
            assert await asyncio.to_thread(http_put, ticket["url"], sd2, ticket["headers"]) == 200
            upload_id = ticket["upload_id"]
            path = f"/agent/v1/uploads/{upload_id}"
            assert (await gateway.http.post(f"{path}:complete", headers=headers)).status_code == 202
            await _end(client, acme, INSPECT_KIND, upload_id)  # no worker runs yet
            answers = await _ask_twice_at_once(gateway, f"{path}:complete", headers)

            async def read() -> dict[str, Any]:
                return (await gateway.http.get(path, headers=headers)).json()  # type: ignore[no-any-return]

            async with ingest_worker():
                upload = await until(read, lambda u: u["status"] != "awaiting_file")
            third = await _started(client, acme, INSPECT_KIND, f"{upload_id}.r3")
            async with runtime(API) as (work, _):
                attempt = (await ingestion.get_upload(work, acme, uuid.UUID(upload_id))).run_attempt
        return answers, upload, attempt, third

    answers, upload, attempt, third = asyncio.run(scenario())

    assert [a.status_code for a in answers] == [202, 202], [a.text for a in answers]
    assert {a.json()["status"] for a in answers} == {"awaiting_file"}
    assert upload["status"] == "inspected"
    assert attempt == 2 and not third  # two requests at once took one attempt


def test_an_agent_resumes_a_stage_that_ended_without_a_result(
    migrated: str, sd2: bytes, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario() -> tuple[str, list[httpx.Response], dict[str, Any], int, bool]:
        acme = await new_tenant(tenants, "acme")
        certificate = await enrolled(agent_ca, acme)
        client = await connect(load_settings())
        async with running_gateway(agent_ca) as gateway:
            headers = gateway.as_agent(certificate)
            async with ingest_worker():
                upload_id = (await sent(gateway, certificate, sd2))["id"]
            async with runtime(API) as (work, _):
                saved = await ingestion.save_mapping(work, acme, uuid.UUID(upload_id), SD2_MAPPING, actor=OPERATOR)
            path = f"/agent/v1/uploads/{upload_id}:ingest"
            body = {"dataset": "demand_history", "mapping_id": str(saved.id)}
            first = await gateway.http.post(path, json=body, headers=headers)
            assert first.status_code == 202, first.text
            batch_id = first.json()["id"]
            await _end(client, acme, STAGE_KIND, upload_id)  # no worker runs now
            answers = await _ask_twice_at_once(gateway, path, headers, body)

            async def read() -> dict[str, Any]:
                return (await gateway.http.get(f"/agent/v1/batches/{batch_id}", headers=headers)).json()  # type: ignore[no-any-return]

            async with ingest_worker():
                batch = await until(read, lambda b: b["status"] not in ("staging", "staged", "validated"))
            third = await _started(client, acme, STAGE_KIND, f"{upload_id}.r3")
            async with runtime(API) as (work, _):
                attempt = (await ingestion.get_batch(work, acme, uuid.UUID(batch_id))).run_attempt
        return batch_id, answers, batch, attempt, third

    batch_id, answers, batch, attempt, third = asyncio.run(scenario())

    assert [a.status_code for a in answers] == [202, 202], [a.text for a in answers]
    assert {(a.json()["id"], a.json()["status"]) for a in answers} == {(batch_id, "staging")}
    assert batch["status"] == "committed"
    assert attempt == 2 and not third


def x509_agent(certificate: x509.Certificate) -> str:
    san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return str(san.get_values_for_type(x509.UniformResourceIdentifier)[0]).rsplit(":", 1)[1]


def test_an_agent_sees_nothing_of_another_tenant_and_nothing_sets_its_tenant(
    migrated: str, sd2: bytes, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> list[httpx.Response]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        acme_agent, globex_agent = await enrolled(agent_ca, acme), await enrolled(agent_ca, globex)
        upload = await sent(gateway, acme_agent, sd2)
        spoofed = {
            **gateway.as_agent(globex_agent),
            "x-tenant-id": str(acme.tenant_id),
            "x-test-tenant": str(acme.tenant_id),
        }
        return [
            await gateway.http.get(f"/agent/v1/uploads/{upload['id']}", headers=spoofed),
            await gateway.http.post(f"/agent/v1/uploads/{upload['id']}:complete", headers=spoofed),
            await gateway.http.post(
                "/agent/v1/uploads",
                json={"filename": "x.csv", "content_type": CSV, "size": 1, "tenant_id": str(acme.tenant_id)},
                headers=spoofed,
            ),
        ]

    read, complete, create = with_gateway(agent_ca, scenario)

    assert [read.status_code, complete.status_code] == [404, 404]
    assert read.json()["code"] == "upload_not_found"
    assert create.status_code == 422  # no body field names a tenant


def test_only_a_current_certificate_of_an_active_agent_is_accepted(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> dict[str, httpx.Response]:
        acme = await new_tenant(tenants, "acme")
        certificate = await enrolled(agent_ca, acme)
        agent_id = uuid.UUID(x509_agent(certificate))
        replaced = agent_ca.issue(acme.tenant_id, agent_id)  # same agent, a certificate the record does not name
        unknown = agent_ca.issue(acme.tenant_id, uuid.uuid4())  # signed, but never enrolled
        other_tenant = agent_ca.issue(uuid.uuid4(), agent_id)  # the agent's id under another tenant
        beat = "/agent/v1/heartbeat"
        found = {
            "current": await gateway.http.post(beat, json={}, headers=gateway.as_agent(certificate)),
            "replaced": await gateway.http.post(beat, json={}, headers=gateway.as_agent(replaced)),
            "unknown": await gateway.http.post(beat, json={}, headers=gateway.as_agent(unknown)),
            "other_tenant": await gateway.http.post(beat, json={}, headers=gateway.as_agent(other_tenant)),
            "none": await gateway.http.post(beat, json={}),
        }
        async with runtime(API) as (work, _):
            await ingestion.revoke_agent(work, acme, agent_id, actor=OPERATOR)
        found["revoked"] = await gateway.http.post(beat, json={}, headers=gateway.as_agent(certificate))
        return found

    found = with_gateway(agent_ca, scenario)

    assert found.pop("current").status_code == 204
    for case, response in found.items():
        assert (response.status_code, response.json()["code"]) == (401, "agent_refused"), case


def test_a_tenant_past_its_open_uploads_gets_429_and_nothing_is_written(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> tuple[list[httpx.Response], int, httpx.Response]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        first, second = await enrolled(agent_ca, acme, "plant 1"), await enrolled(agent_ca, acme, "plant 2")
        racing = await asyncio.gather(*(ask_upload(gateway, agent, 10) for agent in (first, second, first, second)))
        async with runtime(API) as (work, _), work.transaction(acme) as conn:
            recorded = (await conn.exec_driver_sql("SELECT count(*) FROM ingestion.uploads")).scalar_one()
        elsewhere = await ask_upload(gateway, await enrolled(agent_ca, globex), 10)
        return list(racing), recorded, elsewhere

    racing, recorded, elsewhere = with_gateway(agent_ca, scenario, gateway_open_uploads=2)

    assert sorted(r.status_code for r in racing) == [201, 201, 429, 429]
    refused = [r for r in racing if r.status_code == 429]
    assert all(r.json()["code"] == "quota_exceeded" and r.headers["Retry-After"] == "60" for r in refused)
    assert recorded == 2  # a refused request recorded nothing
    assert elsewhere.status_code == 201  # another tenant's quota is its own


def test_the_daily_bytes_quota_counts_declared_sizes(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> list[httpx.Response]:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        return [await ask_upload(gateway, agent, size) for size in (60, 50, 40)]

    within, over, fits = with_gateway(agent_ca, scenario, gateway_daily_upload_bytes=100)

    assert (within.status_code, over.status_code, fits.status_code) == (201, 429, 201)
    assert "daily_bytes" in over.json()["detail"] and int(over.headers["Retry-After"]) > 0


PROBES = {
    "ingestion.demand_snapshots": "max(rows)",  # a fact of the snapshot, beyond the ids a batch names
    "tenancy.tenants": "max(name)",  # who the tenant is, beyond its id and status
    "tenancy.tenants (slug)": "max(slug)",
    "tenancy.tenants (status)": "max(status)",
}


def test_the_gateway_role_reaches_only_agents_uploads_and_batches(migrated: str, connect: Connect) -> None:
    async def scenario() -> dict[str, str]:
        gateway = await connect(INGEST, migrated)
        outcomes: dict[str, str] = {}
        try:
            for table in (
                "ingestion.agents",
                "ingestion.uploads",
                "ingestion.batches",
                "ingestion.column_mappings",
                "ingestion.dq_reports",
                "ingestion.demand_snapshots",
                "forecasting.runs",
                "catalog.items",
                "tenancy.tenants",
                "tenancy.tenants (slug)",
                "tenancy.tenants (status)",
                "audit.events",
                "platform.idempotency_keys",
            ):
                try:
                    await gateway.fetchval(f"SELECT {PROBES.get(table, 'count(*)')} FROM {table.split()[0]}")  # noqa: S608
                    outcomes[table] = "read"
                except asyncpg.InsufficientPrivilegeError:
                    outcomes[table] = "denied"
        finally:
            await gateway.close()
        return outcomes

    outcomes = asyncio.run(scenario())

    assert outcomes == {
        "ingestion.agents": "read",
        "ingestion.uploads": "read",
        "ingestion.batches": "read",
        "ingestion.column_mappings": "read",
        "ingestion.dq_reports": "denied",
        "ingestion.demand_snapshots": "denied",  # its facts; only its ids, which a batch names, are granted
        "forecasting.runs": "denied",
        "catalog.items": "denied",
        "tenancy.tenants": "denied",
        "tenancy.tenants (slug)": "denied",
        "tenancy.tenants (status)": "read",  # to refuse the agents of a closed tenant (ADR-0026)
        "audit.events": "denied",  # it writes events, it never reads them
        "platform.idempotency_keys": "denied",
    }


def test_the_gateway_role_updates_only_the_attempt_and_the_parts_and_only_in_its_tenant(
    migrated: str, sd2: bytes, tenants: list[TenantContext], agent_ca: TestCA, connect: Connect
) -> None:
    async def scenario(gateway: Gateway) -> tuple[set[tuple[str, str]], dict[tuple[str, str], str]]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        certificate = await enrolled(agent_ca, acme)
        upload_id = (await sent(gateway, certificate, sd2))["id"]
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, uuid.UUID(upload_id), SD2_MAPPING, actor=OPERATOR)
        ingested = await gateway.http.post(
            f"/agent/v1/uploads/{upload_id}:ingest",
            json={"dataset": "demand_history"},
            headers=gateway.as_agent(certificate),
        )
        assert ingested.status_code == 202, ingested.text
        rows = {"uploads": uuid.UUID(upload_id), "batches": uuid.UUID(ingested.json()["id"])}

        role = await connect(INGEST, migrated)
        outcomes: dict[tuple[str, str], str] = {}
        try:
            granted = await role.fetch(
                "SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid"
                " WHERE c.oid IN ('ingestion.uploads'::regclass, 'ingestion.batches'::regclass)"
                " AND a.attnum > 0 AND NOT a.attisdropped AND has_column_privilege(c.oid, a.attnum, 'UPDATE')"
            )
            for table, row in rows.items():
                for name, tenant, change in (
                    ("own", acme, "run_attempt = run_attempt"),
                    ("other tenant", globex, "run_attempt = run_attempt"),
                    ("status", acme, "status = status"),
                ):
                    try:
                        async with role.transaction():
                            await role.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant.tenant_id))
                            outcomes[table, name] = await role.execute(
                                f"UPDATE ingestion.{table} SET {change} WHERE id = $1",  # noqa: S608
                                row,
                            )
                    except asyncpg.InsufficientPrivilegeError:
                        outcomes[table, name] = "denied"
        finally:
            await role.close()
        return {(r["relname"], r["attname"]) for r in granted}, outcomes

    granted, outcomes = with_gateway(agent_ca, scenario)

    parts = {("uploads", "multipart_id"), ("uploads", "url_expires_at")}
    assert granted == {("uploads", "run_attempt"), ("batches", "run_attempt"), *parts}
    for table in ("uploads", "batches"):
        assert outcomes[table, "own"] == "UPDATE 1"
        assert outcomes[table, "other tenant"] == "UPDATE 0"
        assert outcomes[table, "status"] == "denied"
