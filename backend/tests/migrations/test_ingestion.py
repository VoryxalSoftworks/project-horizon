"""File uploads end to end (issue #16), on a migrated throwaway database and the local stack's MinIO and Temporal:

- services and tables: mappings are saved per tenant and reused, one upload makes one batch, and a tenant
  sees only its own uploads, mappings and batches (`RecordingStarter` stands in for Temporal);
- workflows: the file goes to the lake by pre-signed URL, a workflow inspects it, another stages it as a
  canonical batch in `raw/` once per upload, and the original stays as it was sent (an in-process worker
  behind the grant interceptor).

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import hashlib
import io
import urllib.error
import urllib.request
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any
from uuid import UUID

import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pytest
from organizations_support import InMemoryOrganizations, no_key
from temporalio.client import Client, WorkflowFailureError
from temporalio.worker import Worker

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.core.clickhouse import ClickHouse, TenantIdentities
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.grants import TenantGrants, tenant_grants_from_settings
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.audit import api as audit
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application import processing
from horizon.modules.ingestion.application.processing import inspect_upload, stage_batch
from horizon.modules.ingestion.domain.errors import FileNotYetReceived
from horizon.modules.ingestion.infrastructure import parsing, tables
from horizon.modules.ingestion.tests.xlsx import workbook
from horizon.modules.ingestion.workflows.uploads import INSPECT_KIND, STAGE_KIND
from horizon.modules.tenancy import api as tenancy

ACTOR = audit.Actor.operator("test")
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

CSV = "text/csv"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MB = 1024 * 1024
SD2_MAPPING = ingestion.ColumnMapping(
    dataset="demand_history",
    columns={
        "period_start": "D2_EMISSAO",
        "item_code": "D2_COD",
        "location_code": "D2_FILIAL",
        "customer_code": "D2_CLIENTE",
        "channel_code": "D2_XCANAL",
        "quantity": "D2_QUANT",
        "value": "D2_TOTAL",
    },
    constants={"observation_state": "observed"},
    options=ingestion.MappingOptions(date_format="%Y%m%d"),
    grain=Grain(frozenset({"item_code", "location_code", "customer_code", "channel_code"}), "week"),
)


@dataclass
class RecordingStarter:
    """Stands in for Temporal: records what would start. The workflow tests below run the real workflows."""

    inspections: list[UUID] = field(default_factory=list)
    stagings: list[tuple[UUID, UUID]] = field(default_factory=list)
    attempts: list[int] = field(default_factory=list)
    # What each attempt's workflow is said to be doing, by attempt; STARTED when not named.
    runs: dict[int, ingestion.Run] = field(default_factory=dict)

    async def start_inspection(self, context: TenantContext, upload_id: UUID, attempt: int) -> ingestion.Run:
        self.inspections.append(upload_id)
        self.attempts.append(attempt)
        return self.runs.get(attempt, ingestion.Run.STARTED)

    async def start_staging(
        self, context: TenantContext, upload_id: UUID, batch_id: UUID, attempt: int
    ) -> ingestion.Run:
        self.stagings.append((upload_id, batch_id))
        self.attempts.append(attempt)
        return self.runs.get(attempt, ingestion.Run.STARTED)


@asynccontextmanager
async def runtime(role: str) -> AsyncIterator[tuple[UnitOfWork, ObjectStorage]]:
    settings = load_settings(local_database_role=role)
    engine = create_database_engine(settings)
    storage = ObjectStorage.from_settings(settings)
    try:
        yield UnitOfWork(engine), storage
    finally:
        await engine.dispose()
        storage.close()


async def new_tenant(tenants: list[TenantContext], slug: str) -> TenantContext:
    async with runtime(API) as (work, _):
        tenant = await tenancy.create_tenant(
            work, slug=slug, name=slug.title(), actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
        )
    tenants.append(TenantContext(tenant.id))
    return tenants[-1]


def http_put(url: str, body: bytes, headers: Mapping[str, str]) -> int:
    request = urllib.request.Request(url, data=body, method="PUT", headers=dict(headers))  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - the local stack's endpoint
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code


async def uploaded(
    context: TenantContext, body: bytes, filename: str = "vendas.csv", content_type: str = CSV
) -> ingestion.Upload:
    """Request a URL as the API, send the file as the tenant would, and inspect it as the worker."""
    async with runtime(API) as (work, storage):
        ticket = await ingestion.request_upload(
            work,
            storage,
            context,
            filename=filename,
            content_type=content_type,
            size=len(body),
            max_bytes=50 * MB,
            actor=ACTOR,
        )
    assert http_put(ticket.url, body, ticket.headers) == 200
    async with runtime(WORKER) as (work, storage):
        return await inspect_upload(work, storage, context, ticket.upload_id, actor=ACTOR)


def reordered(csv: bytes) -> bytes:
    """The same extract with its first two columns swapped: same columns, same header signature."""
    lines = csv.decode().splitlines()
    swapped = [",".join([cells[1], cells[0], *cells[2:]]) for cells in (line.split(",") for line in lines)]
    return ("\n".join(swapped) + "\n").encode()


def test_an_upload_is_inspected_and_its_header_recorded(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario() -> ingestion.Upload:
        acme = await new_tenant(tenants, "acme")
        return await uploaded(acme, sd2)

    upload = asyncio.run(scenario())

    assert upload.status is ingestion.UploadStatus.INSPECTED
    assert upload.filename == "vendas.csv" and upload.key.endswith(f"/uploads/{upload.id}/source.csv")
    assert upload.header is not None and upload.header[:2] == ("D2_FILIAL", "D2_COD")
    assert upload.sha256 is not None and len(upload.sha256) == 64


def test_saved_mapping_is_reused_for_a_matching_header(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    starter = RecordingStarter()

    async def scenario() -> tuple[ingestion.SavedMapping, ingestion.SavedMapping | None, ingestion.Batch]:
        acme = await new_tenant(tenants, "acme")
        first, second = await uploaded(acme, sd2), await uploaded(acme, reordered(sd2), "vendas-fevereiro.csv")
        async with runtime(API) as (work, _):
            saved = await ingestion.save_mapping(work, acme, first.id, SD2_MAPPING, actor=ACTOR)
            found = await ingestion.find_mapping(work, acme, second.id, "demand_history")
            batch = await ingestion.start_ingestion(
                work, starter, acme, second.id, dataset="demand_history", actor=ACTOR
            )
        return saved, found, batch

    saved, found, batch = asyncio.run(scenario())

    assert found is not None and found.id == saved.id and found.mapping == SD2_MAPPING
    assert (batch.mapping_id, batch.mapping_version) == (saved.id, 1)
    assert starter.stagings == [(batch.upload_id, batch.id)]


def test_a_file_with_other_columns_needs_its_own_mapping(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario() -> tuple[ingestion.SavedMapping | None, Exception]:
        acme = await new_tenant(tenants, "acme")
        first = await uploaded(acme, sd2)
        other = await uploaded(acme, b"sku,day,qty\nA,2026-01-05,3\n")
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, first.id, SD2_MAPPING, actor=ACTOR)
            found = await ingestion.find_mapping(work, acme, other.id, "demand_history")
            try:
                await ingestion.start_ingestion(
                    work, RecordingStarter(), acme, other.id, dataset="demand_history", actor=ACTOR
                )
            except ingestion.IngestionError as error:
                return found, error
        raise AssertionError("ingestion started without a mapping")

    found, error = asyncio.run(scenario())

    assert found is None
    assert isinstance(error, ingestion.MappingNotFound)


def test_saving_a_mapping_again_bumps_its_version(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    corrected = ingestion.ColumnMapping(
        dataset=SD2_MAPPING.dataset,
        columns={**SD2_MAPPING.columns, "value": "D2_PRCVEN"},
        constants=SD2_MAPPING.constants,
        options=SD2_MAPPING.options,
        grain=SD2_MAPPING.grain,
    )

    async def scenario() -> tuple[ingestion.SavedMapping, ingestion.SavedMapping, ingestion.SavedMapping | None]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(acme, sd2)
        async with runtime(API) as (work, _):
            first = await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            second = await ingestion.save_mapping(work, acme, upload.id, corrected, actor=ACTOR)
            return first, second, await ingestion.find_mapping(work, acme, upload.id, "demand_history")

    first, second, found = asyncio.run(scenario())

    assert (first.id, first.version) == (second.id, 1) and second.version == 2
    assert found is not None and found.mapping == corrected and found.version == 2


def test_a_mapping_that_does_not_fit_the_file_is_refused(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    wrong = ingestion.ColumnMapping(dataset="demand_history", columns={"period_start": "DATA"}, constants={})

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(acme, sd2)
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, upload.id, wrong, actor=ACTOR)

    with pytest.raises(ingestion.InvalidMapping, match="DATA"):
        asyncio.run(scenario())


def test_one_batch_per_upload(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    starter = RecordingStarter()

    async def scenario() -> tuple[ingestion.Batch, ingestion.Batch, int]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(acme, sd2)
        async with runtime(API) as (work, _):
            saved = await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            first = await ingestion.start_ingestion(
                work, starter, acme, upload.id, dataset="demand_history", actor=ACTOR
            )
            again = await ingestion.start_ingestion(
                work,
                starter,
                acme,
                upload.id,
                dataset="demand_history",
                mapping_id=saved.id,
                actor=ACTOR,
            )
            async with work.transaction(acme) as conn:
                count = (await conn.exec_driver_sql("SELECT count(*) FROM ingestion.batches")).scalar_one()
        return first, again, count

    first, again, count = asyncio.run(scenario())

    assert again == first and count == 1
    # A second start reaches Temporal under the same workflow id, which refuses it (see the workflow tests).
    assert starter.stagings == [(first.upload_id, first.id)] * 2


def test_ingestion_waits_for_an_inspected_upload(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            ticket = await ingestion.request_upload(
                work,
                storage,
                acme,
                filename="a.csv",
                content_type=CSV,
                size=10,
                max_bytes=50 * MB,
                actor=ACTOR,
            )
            await ingestion.start_ingestion(
                work, RecordingStarter(), acme, ticket.upload_id, dataset="demand_history", actor=ACTOR
            )

    with pytest.raises(ingestion.UploadNotReady, match="awaiting_file"):
        asyncio.run(scenario())


def test_a_file_that_differs_from_its_declaration_is_rejected(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> ingestion.Upload:
        acme = await new_tenant(tenants, "acme")
        pdf = b"%PDF-1.7\n\x00\x01binary"
        async with runtime(API) as (work, storage):
            ticket = await ingestion.request_upload(
                work,
                storage,
                acme,
                filename="a.csv",
                content_type=CSV,
                size=len(pdf),
                max_bytes=50 * MB,
                actor=ACTOR,
            )
        assert http_put(ticket.url, pdf, ticket.headers) == 200
        async with runtime(WORKER) as (work, storage):
            return await inspect_upload(work, storage, acme, ticket.upload_id, actor=ACTOR)

    upload = asyncio.run(scenario())

    assert (upload.status, upload.rejection) == (ingestion.UploadStatus.REJECTED, ingestion.Rejection.TYPE_MISMATCH)


def test_a_missing_file_is_waited_for_until_its_url_expires(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> tuple[ingestion.Upload, ingestion.Upload]:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            ticket = await ingestion.request_upload(
                work,
                storage,
                acme,
                filename="a.csv",
                content_type=CSV,
                size=10,
                max_bytes=50 * MB,
                actor=ACTOR,
            )
        async with runtime(WORKER) as (work, storage):
            with pytest.raises(FileNotYetReceived):  # the URL still works: Temporal retries the activity
                await inspect_upload(work, storage, acme, ticket.upload_id, actor=ACTOR)
            waiting = await ingestion.get_upload(work, acme, ticket.upload_id)
            monkeypatch.setattr(processing, "UPLOAD_URL_TTL", timedelta(0))  # the URL has expired
            return waiting, await inspect_upload(work, storage, acme, ticket.upload_id, actor=ACTOR)

    waiting, expired = asyncio.run(scenario())

    assert waiting.status is ingestion.UploadStatus.AWAITING_FILE
    assert (expired.status, expired.rejection) == (ingestion.UploadStatus.REJECTED, ingestion.Rejection.NOT_RECEIVED)


def test_a_spreadsheet_with_too_many_rows_is_rejected_at_inspection(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(parsing, "MAX_ROWS", 2)
    sheet = workbook([["a"], [1], [2], [3]])

    async def scenario() -> ingestion.Upload:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, storage):
            ticket = await ingestion.request_upload(
                work,
                storage,
                acme,
                filename="a.xlsx",
                content_type=XLSX,
                size=len(sheet),
                max_bytes=50 * MB,
                actor=ACTOR,
            )
        assert http_put(ticket.url, sheet, ticket.headers) == 200
        async with runtime(WORKER) as (work, storage):
            return await inspect_upload(work, storage, acme, ticket.upload_id, actor=ACTOR)

    upload = asyncio.run(scenario())

    assert (upload.status, upload.rejection) == (ingestion.UploadStatus.REJECTED, ingestion.Rejection.TOO_MANY_ROWS)


def test_a_file_with_a_header_and_no_rows_fails_as_empty(migrated: str, tenants: list[TenantContext]) -> None:
    header_only = b"D2_FILIAL,D2_COD,D2_CLIENTE,D2_LOJA,D2_XCANAL,D2_EMISSAO,D2_QUANT,D2_PRCVEN,D2_TOTAL\n"

    async def scenario() -> ingestion.Batch:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(acme, header_only)
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            batch = await ingestion.start_ingestion(
                work, RecordingStarter(), acme, upload.id, dataset="demand_history", actor=ACTOR
            )
        async with runtime(WORKER) as (work, storage):
            return await stage_batch(work, storage, acme, batch.id, actor=ACTOR)

    batch = asyncio.run(scenario())

    assert batch.status is ingestion.BatchStatus.FAILED and batch.rows is None
    assert batch.problems == ({"rule": "file", "reason": "empty"},)


def test_another_dataset_or_mapping_for_an_ingested_upload_is_refused(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario() -> list[type[Exception]]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(acme, sd2)
        refused: list[type[Exception]] = []
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            items = ingestion.ColumnMapping(
                dataset="items",
                columns={"item_code": "D2_COD", "description": "D2_COD", "uom": "D2_LOJA"},
                constants={"lifecycle_status": "active"},
            )
            other = await ingestion.save_mapping(work, acme, upload.id, items, actor=ACTOR)
            await ingestion.start_ingestion(
                work, RecordingStarter(), acme, upload.id, dataset="demand_history", actor=ACTOR
            )
            for dataset, mapping_id in (("items", other.id), ("demand_history", other.id)):
                try:
                    await ingestion.start_ingestion(
                        work,
                        RecordingStarter(),
                        acme,
                        upload.id,
                        dataset=dataset,
                        mapping_id=mapping_id,
                        actor=ACTOR,
                    )
                except ingestion.IngestionError as error:
                    refused.append(type(error))
        return refused

    assert asyncio.run(scenario()) == [ingestion.AlreadyIngested, ingestion.MappingNotFound]


def test_another_tenant_sees_no_uploads_mappings_or_batches(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario() -> tuple[list[type[Exception]], dict[str, int]]:
        acme = await new_tenant(tenants, "acme")
        globex = await new_tenant(tenants, "globex")
        upload = await uploaded(acme, sd2)
        errors: list[type[Exception]] = []
        async with runtime(API) as (work, _):
            await ingestion.save_mapping(work, acme, upload.id, SD2_MAPPING, actor=ACTOR)
            batch = await ingestion.start_ingestion(
                work, RecordingStarter(), acme, upload.id, dataset="demand_history", actor=ACTOR
            )
            for attempt in (
                ingestion.get_upload(work, globex, upload.id),
                ingestion.get_batch(work, globex, batch.id),
                ingestion.start_ingestion(
                    work, RecordingStarter(), globex, upload.id, dataset="demand_history", actor=ACTOR
                ),
            ):
                try:
                    await attempt
                except ingestion.IngestionError as error:
                    errors.append(type(error))
            async with work.transaction(globex) as conn:
                counts = {
                    table: (await conn.exec_driver_sql(f"SELECT count(*) FROM ingestion.{table}")).scalar_one()  # noqa: S608 - fixed names
                    for table in ("uploads", "column_mappings", "batches")
                }
        return errors, counts

    errors, counts = asyncio.run(scenario())

    assert errors == [ingestion.UploadNotFound, ingestion.BatchNotFound, ingestion.UploadNotFound]
    assert counts == {"uploads": 0, "column_mappings": 0, "batches": 0}


# ---- workflows -------------------------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Stack:
    client: Client
    starter: ingestion.TemporalStarter
    api: UnitOfWork
    api_storage: ObjectStorage
    worker_storage: ObjectStorage


@dataclass(frozen=True)
class _Resources:
    unit_of_work: UnitOfWork
    storage: ObjectStorage
    clickhouse: ClickHouse | None = None
    identities: TenantIdentities | None = None


def grants() -> TenantGrants:
    found = tenant_grants_from_settings(load_settings())
    assert found is not None
    return found


def with_stack(scenario: Callable[[Stack], Awaitable[Any]]) -> Any:  # noqa: ANN401
    queue = f"test-ingest-{uuid.uuid4().hex[:8]}"

    async def run() -> Any:  # noqa: ANN401
        client = await connect(load_settings())
        async with runtime(WORKER) as (worker_work, worker_storage), runtime(API) as (api_work, api_storage):
            activities = ingestion.worker_activities(_Resources(worker_work, worker_storage))
            async with Worker(
                client,
                task_queue=queue,
                workflows=list(ingestion.WORKFLOWS),
                activities=list(activities),
                interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(worker_work))],
            ):
                starter = ingestion.TemporalStarter(
                    client, grants(), StartedRuns.in_postgres(api_work), task_queue=queue
                )
                return await scenario(Stack(client, starter, api_work, api_storage, worker_storage))

    return asyncio.run(run())


async def send(stack: Stack, context: TenantContext, body: bytes, content_type: str = "text/csv") -> ingestion.Upload:
    """Upload as a tenant would: ask for a URL, PUT the file, say it is sent; wait for the inspection."""
    ticket = await ingestion.request_upload(
        stack.api,
        stack.api_storage,
        context,
        filename="extract",
        content_type=content_type,
        size=len(body),
        max_bytes=50 * MB,
        actor=ACTOR,
    )
    assert http_put(ticket.url, body, ticket.headers) == 200
    await ingestion.complete_upload(stack.api, stack.starter, context, ticket.upload_id)
    await finished(stack, context, INSPECT_KIND, ticket.upload_id)
    return await ingestion.get_upload(stack.api, context, ticket.upload_id)


async def finished(stack: Stack, context: TenantContext, kind: str, upload_id: uuid.UUID) -> str:
    handle = stack.client.get_workflow_handle(workflow_id(str(context.tenant_id), kind, str(upload_id)))
    return str(await handle.result())


async def ingest(
    stack: Stack, context: TenantContext, upload: ingestion.Upload, mapping: ingestion.ColumnMapping
) -> ingestion.Batch:
    await ingestion.save_mapping(stack.api, context, upload.id, mapping, actor=ACTOR)
    batch = await ingestion.start_ingestion(
        stack.api, stack.starter, context, upload.id, dataset=mapping.dataset, actor=ACTOR
    )
    await finished(stack, context, STAGE_KIND, upload.id)
    return await ingestion.get_batch(stack.api, context, batch.id)


def test_csv_and_xlsx_uploads_stage_canonical_demand_history(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    sheet = workbook(
        [
            ["Filial", "Produto", "Semana", "Quantidade", "Valor"],
            ["01", "SKU1", date(2026, 1, 5), 3, 1234.5],
            ["01", "SKU1", date(2026, 1, 12), 0, 0],
        ]
    )
    sheet_mapping = ingestion.ColumnMapping(
        dataset="demand_history",
        columns={
            "location_code": "Filial",
            "item_code": "Produto",
            "period_start": "Semana",
            "quantity": "Quantidade",
            "value": "Valor",
        },
        constants={"observation_state": "observed"},
        options=ingestion.MappingOptions(date_format="%d/%m/%Y", decimal_separator=","),
        grain=Grain(frozenset({"item_code", "location_code"}), "week"),
    )

    async def scenario(stack: Stack) -> tuple[ingestion.Batch, ingestion.Batch, Any, Any]:
        acme = await new_tenant(tenants, "acme")
        csv_batch = await ingest(stack, acme, await send(stack, acme, sd2), SD2_MAPPING)
        xlsx_batch = await ingest(stack, acme, await send(stack, acme, sheet, XLSX), sheet_mapping)
        lake = TenantLake(stack.worker_storage, acme)
        tables = []
        for batch in (csv_batch, xlsx_batch):
            tables.append(await lake.read_table(lake.layout.raw("demand_history", batch.ingest_date, batch.id)))
        return csv_batch, xlsx_batch, *tables

    csv_batch, xlsx_batch, csv_table, xlsx_table = with_stack(scenario)

    source = pacsv.read_csv(io.BytesIO(sd2))
    schema = arrow_schema(CONTRACTS["demand_history"])
    assert csv_batch.status is ingestion.BatchStatus.COMMITTED and csv_batch.rows == source.num_rows
    assert csv_table.schema.equals(schema, check_metadata=True)
    assert pc.sum(csv_table.column("quantity")).as_py() == pc.sum(source.column("D2_QUANT")).as_py()
    assert xlsx_batch.status is ingestion.BatchStatus.COMMITTED and xlsx_batch.rows == 2
    assert xlsx_table.column("period_start").to_pylist() == [date(2026, 1, 5), date(2026, 1, 12)]
    assert xlsx_table.column("value").to_pylist() == [1234.5, 0.0]


def test_upload_is_unchanged_and_linked_to_its_batch(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    async def scenario(stack: Stack) -> tuple[ingestion.Upload, ingestion.Batch]:
        acme = await new_tenant(tenants, "acme")
        upload = await send(stack, acme, sd2)
        return upload, await ingest(stack, acme, upload, SD2_MAPPING)

    upload, batch = with_stack(scenario)

    settings = load_settings(local_database_role=ADMIN)
    admin = ObjectStorage.from_settings(settings)._client
    stored = admin.get_object(Bucket=settings.s3_bucket, Key=upload.key)["Body"].read()
    versions = admin.list_object_versions(Bucket=settings.s3_bucket, Prefix=upload.key).get("Versions", [])
    assert stored == sd2 and upload.sha256 == hashlib.sha256(sd2).hexdigest()
    assert len(versions) == 1  # written once, never replaced
    assert batch.upload_id == upload.id
    assert batch.raw_prefix is not None and batch.raw_prefix.endswith(f"/batch={batch.id}/")


def test_starting_ingestion_twice_yields_one_batch(migrated: str, sd2: bytes, tenants: list[TenantContext]) -> None:
    async def scenario(stack: Stack) -> tuple[ingestion.Batch, ingestion.Batch, ingestion.Batch]:
        acme = await new_tenant(tenants, "acme")
        upload = await send(stack, acme, sd2)
        first = await ingest(stack, acme, upload, SD2_MAPPING)
        again = await ingestion.start_ingestion(
            stack.api, stack.starter, acme, upload.id, dataset="demand_history", actor=ACTOR
        )
        await ingestion.complete_upload(stack.api, stack.starter, acme, upload.id)  # inspected: starts nothing
        return first, again, await ingestion.get_batch(stack.api, acme, first.id)

    first, again, latest = with_stack(scenario)

    assert again.id == first.id and latest.status is ingestion.BatchStatus.COMMITTED
    assert latest.rows == first.rows and latest.finished_at == first.finished_at  # not staged a second time


def test_a_retried_stage_activity_rewrites_no_finished_table(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    """An attempt that wrote the table, then failed before recording it: the retry records it, untouched."""

    async def scenario(stack: Stack) -> tuple[ingestion.Batch, str]:
        acme = await new_tenant(tenants, "acme")
        upload = await send(stack, acme, sd2)
        await ingestion.save_mapping(stack.api, acme, upload.id, SD2_MAPPING, actor=ACTOR)
        async with stack.api.transaction(acme) as conn:  # the batch, as start_ingestion records it, not started
            batch, _ = await tables.insert_batch(
                conn,
                acme.tenant_id,
                upload_id=upload.id,
                dataset="demand_history",
                contract_version=1,
                mapping_id=(await ingestion.find_mapping(stack.api, acme, upload.id, "demand_history")).id,  # type: ignore[union-attr]
                mapping_version=1,
                mapping=SD2_MAPPING.as_dict(),
                ingest_date=date(2026, 12, 11),
            )
        lake = TenantLake(stack.worker_storage, acme)
        prefix = lake.layout.raw("demand_history", batch.ingest_date, batch.id)
        await lake.write_table(prefix, arrow_schema(CONTRACTS["demand_history"]).empty_table())
        await stack.starter.start_staging(acme, upload.id, batch.id, 1)
        await finished(stack, acme, STAGE_KIND, upload.id)
        return await ingestion.get_batch(stack.api, acme, batch.id), prefix.key

    batch, prefix = with_stack(scenario)

    settings = load_settings(local_database_role=ADMIN)
    admin = ObjectStorage.from_settings(settings)._client
    versions = admin.list_object_versions(Bucket=settings.s3_bucket, Prefix=prefix).get("Versions", [])
    assert batch.status is ingestion.BatchStatus.COMMITTED and batch.rows == 0  # the table that was there
    assert sorted(v["Key"].rsplit("/", 1)[1] for v in versions) == ["_manifest.json", "part-00000.parquet"]


def test_a_file_that_does_not_conform_fails_its_batch_with_counts_only(
    migrated: str, tenants: list[TenantContext]
) -> None:
    body = (
        b"D2_FILIAL,D2_COD,D2_CLIENTE,D2_LOJA,D2_XCANAL,D2_EMISSAO,D2_QUANT,D2_PRCVEN,D2_TOTAL\n"
        b"01,A,C1,01,X,20260105,3,1,3\n01,A,C1,01,X,20260112,secret,1,3\n"
    )

    async def scenario(stack: Stack) -> ingestion.Batch:
        acme = await new_tenant(tenants, "acme")
        return await ingest(stack, acme, await send(stack, acme, body), SD2_MAPPING)

    batch = with_stack(scenario)

    assert batch.status is ingestion.BatchStatus.FAILED and batch.raw_prefix is None
    assert batch.problems == ({"rule": "type", "column": "quantity", "rows": 1, "first_rows": [1]},)
    assert "secret" not in str(batch.problems)


def test_a_grant_for_one_tenant_cannot_ingest_another_tenants_upload(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario(stack: Stack) -> tuple[BaseException, ingestion.Batch]:
        acme = await new_tenant(tenants, "acme")
        globex = await new_tenant(tenants, "globex")
        upload = await send(stack, acme, sd2)
        await ingestion.save_mapping(stack.api, acme, upload.id, SD2_MAPPING, actor=ACTOR)
        async with stack.api.transaction(acme) as conn:
            saved = await ingestion.find_mapping(stack.api, acme, upload.id, "demand_history")
            assert saved is not None
            batch, _ = await tables.insert_batch(
                conn,
                acme.tenant_id,
                upload_id=upload.id,
                dataset="demand_history",
                contract_version=1,
                mapping_id=saved.id,
                mapping_version=1,
                mapping=SD2_MAPPING.as_dict(),
                ingest_date=date(2026, 12, 11),
            )
        # Globex's grant, naming Acme's batch: the activity runs bound to Globex, where no such batch exists.
        await stack.starter.start_staging(globex, upload.id, batch.id, 1)
        try:
            await finished(stack, globex, STAGE_KIND, upload.id)
        except WorkflowFailureError as failure:
            return failure, await ingestion.get_batch(stack.api, acme, batch.id)
        raise AssertionError("another tenant's batch was staged")

    failure, untouched = with_stack(scenario)

    assert "batch_not_found" in repr(failure.cause.cause)  # type: ignore[union-attr]
    assert untouched.status is ingestion.BatchStatus.STAGING and untouched.raw_prefix is None
