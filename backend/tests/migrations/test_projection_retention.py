"""Operating the ClickHouse projections (issue #281), on throwaway ClickHouse and PostgreSQL databases: the retention
identity, the weekly retention pass and the re-drive of one run's load. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from temporalio.worker import Worker
from test_backtest_runs import history, week
from test_clickhouse_projections import (
    ACCESS_DENIED,
    SPIKE,
    Loading,
    lake_rows,
    run_with_serving,
    serving,
)
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, manifest
from test_ingestion import grants, new_tenant, runtime

from horizon.core.clickhouse import ClickHouseError, provision_retention, provision_tenant
from horizon.core.db_roles import API, WORKER
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.application.pins import pin_published_run_in
from horizon.modules.forecasting.application.projections import ProjectionPruned, redrive_run, request_redrive
from horizon.modules.forecasting.application.retention import Pruned, enroll_retention, prune_projections
from horizon.modules.forecasting.domain.errors import RunNotPublished
from horizon.modules.forecasting.domain.retention import GRACE, RETENTION_KIND
from horizon.modules.forecasting.workflows.projection import ProjectionActivities
from horizon.modules.forecasting.workflows.retention_starter import start_due_retention, start_redrive
from horizon.modules.ingestion import api as ingestion

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

LATER = timedelta(days=1) + GRACE  # a `now` past every test run's grace


def with_retention(tenants: list[TenantContext], scenario: Callable[[Loading, UnitOfWork], Awaitable[None]]) -> None:
    """The worker's side (`Loading`) and the API's unit of work, which the operator commands run as and which
    reads the audit log."""

    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        async with serving() as s, runtime(WORKER) as (work, storage), runtime(API) as (api, _):
            await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
            await provision_retention(s.clickhouse, s.admin, s.identities)
            await scenario(Loading(s, work, storage, acme, snapshot, tenants), api)

    asyncio.run(main())


async def prune(x: Loading, now: datetime, tenant: TenantContext | None = None) -> Pruned:
    retention = await x.serving.identities.retention(x.serving.clickhouse.database)
    return await prune_projections(x.work, x.serving.clickhouse, retention, tenant or x.acme, now=now, actor=ACTOR)


async def published(x: Loading, run_id: uuid.UUID) -> None:
    assert await runs.publish_run(
        x.work, x.acme, run_id, actor=ACTOR, projections=[forecasting.projection_ready(x.work)]
    )


async def forecast_rows(x: Loading, run_id: uuid.UUID, tenant: TenantContext | None = None) -> int:
    return await x.rows("SELECT count() AS n FROM forecast WHERE run_id = {r:UUID}", {"r": run_id}, tenant)


async def events(api: UnitOfWork, x: Loading, action: str) -> list[Any]:
    async with api.transaction(x.acme) as connection:
        found = await connection.execute(
            text("SELECT details FROM audit.events WHERE action = :a ORDER BY occurred_at"), {"a": action}
        )
        return [row[0] for row in found]


def test_the_retention_user_deletes_and_cannot_read_or_write(clickhouse_database: str) -> None:
    async def scenario(s: Any) -> None:  # noqa: ANN401
        await provision_retention(s.clickhouse, s.admin, s.identities)
        retention = await s.identities.retention(s.clickhouse.database)
        tenant_id = await s.tenant()
        params = {"tenant": tenant_id, "run": uuid.uuid4()}

        for statement in ("SELECT count() FROM forecast", "SELECT count() FROM demand_history"):
            with pytest.raises(ClickHouseError) as refused:
                await s.clickhouse.query(retention, statement)
            assert refused.value.code == ACCESS_DENIED
        with pytest.raises(ClickHouseError) as refused:
            await s.clickhouse.execute(retention, SPIKE, params)
        assert refused.value.code == ACCESS_DENIED
        await s.clickhouse.execute(
            retention, "DELETE FROM forecast WHERE tenant_id = {tenant:UUID} AND run_id = {run:UUID}", params
        )

    run_with_serving(scenario)


def test_retention_drops_replaced_runs_and_only_the_history_no_kept_run_uses(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        old = await x.completed_run()
        await x.project(old)
        await published(x, old)
        later = await committed(x.acme, b"sku,week,qty\nA," + str(week(0)).encode() + b",99\n")  # rewrites a month
        new = await x.completed_run(later)
        await x.project(new)
        await published(x, new)
        now = datetime.now(UTC)

        assert await prune(x, now) == Pruned(0, 0, 0)  # within the grace: nothing goes
        done = await prune(x, now + LATER)
        again = await prune(x, now + LATER)

        kept_files = {f.file.sha256: f.file.rows for f in later.files}
        dropped = {f.file.sha256 for f in x.snapshot.files} - set(kept_files)
        assert done == Pruned(1, 1, len(dropped)) and dropped
        assert again == Pruned(0, 0, 0)
        assert await forecast_rows(x, old) == 0
        assert await forecast_rows(x, new) == await lake_rows(x.storage, x.acme, new)
        assert (
            await x.rows("SELECT count() AS n FROM snapshot_files WHERE snapshot_id = {s:UUID}", {"s": x.snapshot.id})
            == 0
        )
        assert await x.rows("SELECT count() AS n FROM demand_history", {}) == sum(kept_files.values())
        assert (await forecasting.published_run(x.work, x.acme, "default")).id == new  # type: ignore[union-attr]
        assert await events(api, x, "projection.pruned") == [{"runs": 1, "snapshots": 1, "history_files": len(dropped)}]
        with pytest.raises(ProjectionPruned):
            await x.project(old)
        assert not await forecasting.projection_ready(x.work)(x.acme, old)  # never published again

    with_retention(tenants, scenario)


async def planned(api: UnitOfWork, x: Loading, run_id: uuid.UUID) -> None:
    async with api.transaction(x.acme) as connection:
        await pin_published_run_in(connection, x.acme, run_id)


async def replaced(x: Loading, snapshot: ingestion.DemandSnapshot | None = None) -> uuid.UUID:
    """A newer run takes the pointer."""
    new = await (x.completed_run() if snapshot is None else x.completed_run(snapshot))
    await x.project(new)
    await published(x, new)
    return new


def test_a_run_a_plan_is_built_on_is_never_pruned(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        old = await x.completed_run()
        await x.project(old)
        await published(x, old)
        await planned(api, x, old)
        await planned(api, x, old)  # a second plan on the same run
        later = await committed(x.acme, b"sku,week,qty\nA," + str(week(0)).encode() + b",99\n")  # rewrites a month
        middle = await replaced(x, later)
        new = await replaced(x, later)
        files = await x.rows("SELECT count() AS n FROM snapshot_files", {})
        history_rows = await x.rows("SELECT count() AS n FROM demand_history", {})

        done = await prune(x, datetime.now(UTC) + LATER)

        assert done.runs == 1  # the one between them, which no plan uses
        assert await forecast_rows(x, middle) == 0
        for kept in (old, new):
            assert await forecast_rows(x, kept) == await lake_rows(x.storage, x.acme, kept) > 0
        # Only the plan's run uses the first snapshot, and its history stays too.
        assert await x.rows("SELECT count() AS n FROM snapshot_files", {}) == files
        assert await x.rows("SELECT count() AS n FROM demand_history", {}) == history_rows
        with pytest.raises(RunNotPublished):
            await planned(api, x, middle)

    with_retention(tenants, scenario)


def test_retention_waits_for_a_plan_being_made(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        old = await x.completed_run()
        await x.project(old)
        await published(x, old)
        async with api.transaction(x.acme) as connection:
            await pin_published_run_in(connection, x.acme, old)
            await replaced(x)
            pruning = asyncio.create_task(prune(x, datetime.now(UTC) + LATER))
            await asyncio.sleep(1)
            assert not pruning.done()  # it cannot see the plan yet, and does not decide without it

        assert await pruning == Pruned(0, 0, 0)
        assert await forecast_rows(x, old) > 0

    with_retention(tenants, scenario)


def test_a_run_never_published_is_kept_through_the_grace_then_dropped(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        run_id = await x.completed_run()
        await x.project(run_id)
        now = datetime.now(UTC)

        assert await prune(x, now + GRACE - timedelta(hours=1)) == Pruned(0, 0, 0)
        assert (await prune(x, now + LATER)).runs == 1
        assert await forecast_rows(x, run_id) == 0

    with_retention(tenants, scenario)


def test_a_failed_run_is_not_pruned_and_holds_no_history(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        old = await x.completed_run()
        await x.project(old)
        failed = uuid.uuid4()  # on the same snapshot, failed: it never loads anything
        await runs.register_run(x.work, x.acme, failed, manifest(x.snapshot.id), code_version="test", actor=ACTOR)
        await runs.end_run(x.work, x.acme, failed, runs.RunStatus.FAILED, actor=ACTOR)

        done = await prune(x, datetime.now(UTC) + LATER)

        assert done == Pruned(1, 1, len({f.file.sha256 for f in x.snapshot.files}))
        assert await x.rows("SELECT count() AS n FROM demand_history", {}) == 0

    with_retention(tenants, scenario)


def test_retention_leaves_another_tenants_rows_of_the_same_run_id(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        run_id = await x.completed_run()
        await x.project(run_id)
        globex = await new_tenant(x.tenants, "globex")
        s = x.serving
        await provision_tenant(s.clickhouse, s.admin, s.identities, globex.tenant_id)
        await s.clickhouse.execute(
            await s.identities.batch(globex.tenant_id), SPIKE, {"tenant": globex.tenant_id, "run": run_id}
        )

        await prune(x, datetime.now(UTC) + LATER)
        nothing = await prune(x, datetime.now(UTC) + LATER, globex)  # globex has no runs in PostgreSQL

        assert await forecast_rows(x, run_id) == 0
        assert await forecast_rows(x, run_id, globex) == 1
        assert nothing == Pruned(0, 0, 0)

    with_retention(tenants, scenario)


def test_a_redrive_loads_a_failed_run_once_and_is_audited(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        run_id = await x.completed_run()  # completed, its load never ran
        s = x.serving
        started: list[uuid.UUID] = []

        async def start() -> str:
            started.append(run_id)
            return "t-x:projection-redrive:y"

        await request_redrive(api, x.acme, run_id, start, actor=ACTOR)
        first = await redrive_run(x.work, x.storage, s.clickhouse, s.identities, x.acme, run_id, actor=ACTOR)
        again = await redrive_run(x.work, x.storage, s.clickhouse, s.identities, x.acme, run_id, actor=ACTOR)

        assert started == [run_id] and first == again
        assert await forecast_rows(x, run_id) == first.forecast_rows == await lake_rows(x.storage, x.acme, run_id)
        assert await events(api, x, "projection.redrive_requested") == [{"workflow_id": "t-x:projection-redrive:y"}]
        assert [e["already_loaded"] for e in await events(api, x, "projection.reloaded")] == [0, 1]

    with_retention(tenants, scenario)


def test_a_redrive_of_a_pruned_or_unknown_run_starts_nothing(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        run_id = await x.completed_run()
        await x.project(run_id)
        await prune(x, datetime.now(UTC) + LATER)
        started: list[str] = []

        async def start() -> str:
            started.append("started")
            return "never"

        with pytest.raises(ProjectionPruned):
            await request_redrive(api, x.acme, run_id, start, actor=ACTOR)
        with pytest.raises(forecasting.RunNotFound):
            await request_redrive(api, x.acme, uuid.uuid4(), start, actor=ACTOR)
        assert started == []
        assert await events(api, x, "projection.redrive_requested") == []

    with_retention(tenants, scenario)


def test_the_scheduler_starts_the_weekly_pass_and_an_operator_a_redrive(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        s = x.serving
        client = await connect(load_settings())
        activities = ProjectionActivities(x.work, x.storage, s.clickhouse, s.identities)
        async with Worker(
            client,
            task_queue=forecasting.PROJECTION_TASK_QUEUE,
            workflows=list(forecasting.PROJECTION_WORKFLOWS),
            activities=[activities.project, activities.redrive, activities.prune],
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(x.work))],
        ):
            run_id = await x.completed_run()
            redrive = await start_redrive(
                client, grants(), StartedRuns.in_postgres(api), x.acme, run_id, now=datetime.now(UTC)
            )
            loaded = await client.get_workflow_handle(redrive).result()

            due = datetime.now(UTC) + LATER
            following = await start_due_retention(client, grants(), StartedRuns.in_postgres(api), x.acme, due, due)
            again = await start_due_retention(
                client, grants(), StartedRuns.in_postgres(api), x.acme, due, due
            )  # the same week: nothing new
            pruned_workflow = f"t-{x.acme.tenant_id}:{RETENTION_KIND}:{due.date().isoformat()}"
            pruned = await client.get_workflow_handle(pruned_workflow).result()

        assert loaded == await lake_rows(x.storage, x.acme, run_id)
        assert pruned == 1 and following == again and following > due
        assert following.weekday() == 6 and following - due <= timedelta(days=7)
        assert await forecast_rows(x, run_id) == 0

    with_retention(tenants, scenario)


def test_enrolling_makes_the_weekly_pass_due_once(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        now = datetime(2026, 12, 19, 12, tzinfo=UTC)  # a Saturday
        first = await enroll_retention(api, x.acme, now=now)
        again = await enroll_retention(api, x.acme, now=now)
        async with api.transaction(x.acme) as connection:
            rows = (
                await connection.execute(
                    text("SELECT due_at FROM core.due_work WHERE kind = :k"), {"k": RETENTION_KIND}
                )
            ).all()

        assert first == again == datetime(2026, 12, 20, 4, tzinfo=UTC)
        assert [row[0] for row in rows] == [first]

    with_retention(tenants, scenario)
