"""Sample data for a trial tenant (issue #49) on a migrated throwaway database and the local stack: the operator's
command, then the scheduler's ticks and in-process workers until a forecast is published.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from temporalio.client import Client
from temporalio.worker import Worker
from test_audit_integrity import Connect, as_owner
from test_ingestion import ACTOR, RecordingStarter, grants, new_tenant, runtime, uploaded

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.db_roles import API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.schedules import put_due, run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.entrypoints import admin
from horizon.entrypoints import worker as entrypoint
from horizon.entrypoints.scheduler import starters
from horizon.modules.catalog.application.entities import create_entity_in
from horizon.modules.forecasting.domain.run_places import RunCaps
from horizon.modules.forecasting.domain.runs import RunStatus
from horizon.modules.forecasting.infrastructure import runs_table
from horizon.modules.forecasting.workflows.first_run import FirstRuns
from horizon.modules.forecasting.workflows.run_input import RUN_KIND
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.domain.mapping import header_signature
from horizon.modules.ingestion.infrastructure import tables
from horizon.modules.trials import api as trials
from horizon.modules.trials.application.sample import _record
from horizon.modules.trials.domain import sample as sample_of
from horizon.synthetic import resolve, write_dataset

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

UNTIL = date(2026, 12, 28)  # a Monday
INGEST = (ingestion.INGEST_TASK_QUEUE,)
EVERY_QUEUE = (*INGEST, entrypoint.FORECAST_TASK_QUEUE, entrypoint.FORECAST_COMPUTE_QUEUE)
PAGE = PageParams(100, None)
CAPS = RunCaps(series_per_run=5000, run_concurrency=1)


@pytest.fixture(scope="module")
def sample(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The files of the worker image, of fewer series so that a run takes seconds."""
    out = tmp_path_factory.mktemp("sample")
    write_dataset(resolve("sample", series=40, until=UNTIL), out)
    return out / "canonical"


@dataclass
class Forecasts:
    """Runs that are asked for and never computed: each says what the test tells it."""

    started: list[UUID] = field(default_factory=list)
    outcome: trials.RunProgress = "running"

    async def progress(self, context: TenantContext, run_id: UUID, now: datetime) -> trials.RunProgress:
        return self.outcome if run_id in self.started else "absent"

    async def start(self, context: TenantContext, run_id: UUID, **snapshots: object) -> None:
        self.started.append(run_id)


@dataclass
class Loading:
    client: Client
    api_work: UnitOfWork  # the scheduler runs as api_rt
    ticks: int = 0

    async def tick(self) -> int:
        """One tick of the scheduler's own starter, a step later than the one before. Returns the failures."""
        kinds = {trials.SAMPLE_KIND: starters(self.api_work, self.client, grants(), caps=CAPS)[trials.SAMPLE_KIND]}
        self.ticks += 1
        now = datetime.now(UTC) + self.ticks * timedelta(seconds=6)
        return (await run_due(self.api_work.engine, kinds, now=now)).failed

    async def due(self) -> int:
        async with self.api_work.engine.connect() as connection:
            query = text("SELECT count(*) FROM core.due_work WHERE kind = :kind")
            return int((await connection.execute(query, {"kind": trials.SAMPLE_KIND})).scalar_one())

    async def until_done(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while await self.due():
            assert await self.tick() == 0
            assert time.monotonic() < deadline, "the sample was not loaded in time"
            await asyncio.sleep(0.5)

    async def advance(self, context: TenantContext, forecasts: trials.Forecasts) -> datetime | None:
        """A step with `forecasts` in place of real runs."""
        runs = StartedRuns.in_postgres(self.api_work)
        return await trials.advance_sample(
            self.api_work,
            ingestion.TemporalStarter(self.client, grants(), runs),
            trials.TemporalSampleFiles(self.client, grants(), runs),
            forecasts,
            context,
            datetime.now(UTC),
        )

    async def counts(self, context: TenantContext) -> dict[str, int]:
        async with self.api_work.transaction(context) as connection:
            return {
                table: int((await connection.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one())  # noqa: S608
                for table in (
                    "ingestion.uploads",
                    "ingestion.batches",
                    "ingestion.demand_snapshots",
                    "ingestion.inventory_snapshots",
                    "forecasting.runs",
                )
            }


@asynccontextmanager
async def loading(sample: Path | None, queues: Sequence[str] = INGEST) -> AsyncIterator[Loading]:
    client = await connect(load_settings())
    async with AsyncExitStack() as stack:
        work, storage = await stack.enter_async_context(runtime(WORKER))
        api_work, _ = await stack.enter_async_context(runtime(API))
        executor = stack.enter_context(ThreadPoolExecutor(max_workers=8))
        resources = entrypoint.Resources(work, storage, "test", sample_data=sample)
        for queue in queues:
            registration = entrypoint.registration_of(queue)
            worker = Worker(
                client,
                task_queue=queue,
                workflows=list(registration.workflows),
                activities=[made for factory in registration.activity_factories for made in factory(resources)],
                activity_executor=executor,
                interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
            )
            await stack.enter_async_context(worker)
        yield Loading(client, api_work)


async def command(context: TenantContext) -> None:
    await admin._load_sample(load_settings(), context.tenant_id)  # noqa: SLF001 - what `admin sample-load` runs


async def actions(work: UnitOfWork, context: TenantContext, action: str) -> list[dict[str, Any]]:
    async with work.transaction(context) as connection:
        found = await connection.execute(text("SELECT * FROM audit.events WHERE action = :action"), {"action": action})
        return [dict(row) for row in found.mappings()]


def test_a_new_tenant_ends_with_a_published_forecast(migrated: str, sample: Path, tenants: list[TenantContext]) -> None:
    rows = json.loads((sample.parent / "manifest.json").read_text(encoding="utf-8"))["rows"]

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await command(acme)
        async with loading(sample, EVERY_QUEUE) as made:
            await made.until_done(240)

            uploads, _ = await ingestion.list_uploads(made.api_work, acme, PAGE)
            batches = [await ingestion.get_batch(made.api_work, acme, u.batch.id) for u in uploads if u.batch]
            assert {batch.status for batch in batches} == {ingestion.BatchStatus.COMMITTED}
            assert {batch.dataset: batch.rows for batch in batches} == {
                name.removeprefix("canonical/"): count for name, count in rows.items() if name.startswith("canonical/")
            }
            async with made.api_work.transaction(acme) as connection:
                published = await runs_table.published_run_id(connection, "default")
                assert published is not None
                run = await runs_table.get_run(connection, published)
            assert run is not None and run.status is RunStatus.COMPLETED
            assert (run.as_of, run.horizon) == (UNTIL, 13)
            assert run.inventory_snapshot_id is not None

            before = await made.counts(acme)
            await command(acme)  # the same command again
            assert await made.tick() == 0
            assert (await made.due(), await made.counts(acme)) == (0, before)

    asyncio.run(scenario())


def test_a_repeat_or_a_stop_loads_nothing_twice(
    migrated: str, sample: Path, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await command(acme)
        await command(acme)
        forecasts = Forecasts()
        real = {name: getattr(ingestion.TemporalStarter, name) for name in ("start_inspection", "start_staging")}
        calls = 0

        def stopping(name: str) -> Any:  # noqa: ANN401
            async def start(self: ingestion.TemporalStarter, *args: Any) -> ingestion.Run:  # noqa: ANN401
                nonlocal calls
                calls += 1
                if calls % 4 == 0:  # the process dies between a row and its start
                    raise ConnectionError("stopped")
                run: ingestion.Run = await real[name](self, *args)
                return run

            return start

        for name in real:
            monkeypatch.setattr(ingestion.TemporalStarter, name, stopping(name))
        record, recorded = ingestion.record_placed_upload, 0

        async def record_or_stop(*args: Any, **values: Any) -> None:  # noqa: ANN401
            nonlocal recorded
            recorded += 1
            if recorded == 5:  # once, with four of the nine written
                raise ConnectionError("stopped")
            await record(*args, **values)

        monkeypatch.setattr(ingestion, "record_placed_upload", record_or_stop)
        stops = 0
        async with loading(sample) as made:
            deadline = time.monotonic() + 120
            while not forecasts.started:
                assert time.monotonic() < deadline, "the sample was not loaded in time"
                try:
                    await made.advance(acme, forecasts)
                except ConnectionError:
                    stops += 1
                await asyncio.sleep(0.3)
            assert await made.advance(acme, forecasts) is not None  # the run goes on
            forecasts.outcome = "done"
            assert await made.advance(acme, forecasts) is None

            assert recorded == 5 + 9 and stops > 1 and len(forecasts.started) == 1
            assert await made.counts(acme) == {
                "ingestion.uploads": 9,
                "ingestion.batches": 9,
                "ingestion.demand_snapshots": 1,
                "ingestion.inventory_snapshots": 1,
                "forecasting.runs": 0,
            }

    asyncio.run(scenario())


def test_a_tenant_with_its_own_data_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await uploaded(acme, b"sku,week,qty\nA,2026-01-05,1\n")
        async with loading(None) as made:
            before = await made.counts(acme)
            with pytest.raises(trials.SampleDataRefused, match="data of its own"):
                await command(acme)
            assert (await made.due(), await made.counts(acme)) == (0, before)
            assert await actions(made.api_work, acme, "sample_data.requested") == []

            # The tenant sent a file after the command was accepted: nothing of the sample follows it.
            async with made.api_work.transaction(acme) as connection:
                await put_due(connection, acme.tenant_id, trials.SAMPLE_KIND, trials.SAMPLE_ITEM, datetime.now(UTC))
            assert await made.tick() == 0
            assert (await made.due(), await made.counts(acme)) == (0, before)

    asyncio.run(scenario())


def test_a_tenant_that_is_not_active_is_refused(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await as_owner(
            connect,
            migrated,
            acme,
            "ALTER TABLE tenancy.tenants DISABLE TRIGGER USER",
            "UPDATE tenancy.tenants SET status = 'closing'",
            "ALTER TABLE tenancy.tenants ENABLE TRIGGER USER",
        )
        with pytest.raises(trials.SampleDataRefused, match="not active"):
            await command(acme)
        async with loading(None) as made:
            assert (await made.due(), set((await made.counts(acme)).values())) == (0, {0})
            assert await actions(made.api_work, acme, "sample_data.requested") == []

    asyncio.run(scenario())


def test_another_tenant_sees_nothing(migrated: str, sample: Path, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        forecasts = Forecasts()
        async with loading(sample) as made:
            deadline = time.monotonic() + 60
            while not (await made.counts(acme))["ingestion.uploads"]:
                assert time.monotonic() < deadline
                await made.advance(acme, forecasts)
                await asyncio.sleep(0.3)

            assert (await ingestion.list_uploads(made.api_work, other, PAGE))[0] == []
            assert set((await made.counts(other)).values()) == {0}
            mine, _ = await ingestion.list_uploads(made.api_work, acme, PAGE)
            assert all(upload.key.startswith(f"tenant={acme.tenant_id}/uploads/") for upload in mine)
            for upload in mine:  # an id of the other tenant's files names nothing here
                with pytest.raises(ingestion.UploadNotFound):
                    await ingestion.get_upload(made.api_work, other, upload.id)

    asyncio.run(scenario())


def test_the_request_is_audited(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        await command(acme)
        async with runtime(API) as (work, _):
            (event,) = await actions(work, acme, "sample_data.requested")
            assert (event["actor_type"], event["actor_id"]) == ("operator", "sample-load")
            assert event["target_id"] == str(acme.tenant_id)
            assert await actions(work, other, "sample_data.requested") == []

    asyncio.run(scenario())


def test_an_image_without_the_files_fails_and_is_tried_again(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        async with loading(None) as made:
            with pytest.raises(trials.SampleLoadFailed):
                for _ in range(60):
                    await made.advance(acme, Forecasts())
                    await asyncio.sleep(0.3)
            assert (await made.counts(acme))["ingestion.uploads"] == 0

    asyncio.run(scenario())


def test_a_tenant_with_typed_master_data_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        async with loading(None) as made:
            async with made.api_work.transaction(acme) as connection:
                await put_due(connection, acme.tenant_id, trials.SAMPLE_KIND, trials.SAMPLE_ITEM, datetime.now(UTC))
                await create_entity_in(
                    connection,
                    acme,
                    "items",
                    {"item_code": "SKU1", "description": "One", "uom": "UN", "lifecycle_status": "active"},
                    actor=ACTOR,
                )
            assert await made.tick() == 0  # typed in after the command was accepted
            assert (await made.due(), set((await made.counts(acme)).values())) == (0, {0})
            with pytest.raises(trials.SampleDataRefused, match="data of its own"):
                await command(acme)

    asyncio.run(scenario())


def test_a_refused_file_ends_in_a_failure(
    migrated: str, sample: Path, tenants: list[TenantContext], tmp_path: Path
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        copy = Path(shutil.copytree(sample, tmp_path / "sample"))
        (copy / "items.parquet").write_bytes(b"no table at all")
        async with loading(copy) as made:
            with pytest.raises(trials.SampleLoadFailed, match="items was rejected"):
                for _ in range(100):
                    await made.advance(acme, Forecasts())
                    await asyncio.sleep(0.3)

    asyncio.run(scenario())


def test_a_step_that_keeps_failing_is_told_and_holds_no_other_back(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    class NoFiles:
        async def sizes(self, context: TenantContext) -> None:
            raise AssertionError("the uploads are recorded")

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        ids = sample_of.upload_ids(acme.tenant_id)
        async with runtime(API) as (work, _), runtime(WORKER) as (worker, _):

            async def advance() -> RecordingStarter:
                starter = RecordingStarter()  # Temporal is asked for everything, and nothing ends
                try:
                    await trials.advance_sample(work, starter, NoFiles(), Forecasts(), acme, datetime.now(UTC))
                except trials.SampleLoadFailed as error:
                    failures.append(str(error))
                return starter

            failures: list[str] = []
            await _record(work, acme, dict.fromkeys(ids, 100))
            await as_owner(
                connect,
                migrated,
                acme,
                "UPDATE ingestion.uploads SET run_attempt = 4 WHERE filename = 'items.parquet'",
            )
            assert set((await advance()).inspections) == set(ids.values())
            assert failures == ["the workflow of items keeps failing"]

            async with worker.transaction(acme) as connection:
                for name, upload_id in ids.items():
                    header = CONTRACTS[name].names
                    signature = header_signature(header)
                    assert await tables.mark_inspected(
                        connection, upload_id, sha256="0" * 64, header=header, header_signature=signature
                    )
            phase = {ids[name] for name in sample_of.PHASES[0]}
            assert {upload_id for upload_id, _ in (await advance()).stagings} == phase
            assert len(failures) == 1
            await as_owner(
                connect, migrated, acme, "UPDATE ingestion.batches SET run_attempt = 4 WHERE dataset = 'items'"
            )
            assert {upload_id for upload_id, _ in (await advance()).stagings} == phase
            assert len(failures) == 2

    asyncio.run(scenario())


def test_a_first_run_that_ends_badly_is_told_and_not_started_again(
    migrated: str, sample: Path, tenants: list[TenantContext]
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        run_id = sample_of.run_id(acme.tenant_id)
        async with loading(sample) as made:  # no forecast worker: the run waits
            runs = FirstRuns(made.api_work, made.client, grants(), StartedRuns.in_postgres(made.api_work), CAPS)
            deadline = time.monotonic() + 120
            while await runs.progress(acme, run_id, datetime.now(UTC)) == "absent":
                assert time.monotonic() < deadline, "the sample was not loaded in time"
                await made.advance(acme, runs)
                await asyncio.sleep(0.3)
            assert await made.advance(acme, runs) is not None  # it waits, and is not asked for again
            assert len(await actions(made.api_work, acme, "forecast_run.requested")) == 1

            handle = made.client.get_workflow_handle(workflow_id(str(acme.tenant_id), RUN_KIND, str(run_id)))
            await handle.terminate()
            for _ in range(2):
                with pytest.raises(trials.SampleLoadFailed, match="published forecast"):
                    await made.advance(acme, runs)
            assert len(await actions(made.api_work, acme, "forecast_run.requested")) == 1

    asyncio.run(scenario())
