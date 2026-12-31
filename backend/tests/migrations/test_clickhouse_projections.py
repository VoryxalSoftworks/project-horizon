"""ClickHouse serving projections (issue #18), on a throwaway ClickHouse database at the latest migration and a
migrated throwaway PostgreSQL database: tenant identities, row policies and profiles; the load of a run's forecast
and its snapshot's history; and publication waiting for it. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from temporalio.client import WorkflowFailureError
from temporalio.worker import Worker
from test_backtest_runs import WEEKS, history, week
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, COMPUTE, manifest, place, produced
from test_ingestion import grants, new_tenant, runtime

from horizon.core.clickhouse import (
    UNREACHABLE,
    ClickHouse,
    ClickHouseError,
    Credentials,
    TenantIdentities,
    admin_credentials,
    batch_name,
    create_tenant_users,
    ensure_service_users,
    provision_tenant,
    reader_name,
)
from horizon.core.clickhouse_migrations import MIGRATIONS, MigrationError, migrate
from horizon.core.db_roles import ADMIN, WORKER
from horizon.core.lake import TableManifest, TablePart, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.entrypoints import admin, clickhouse_migrate
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.workflows.forecast_run import ForecastActivities
from horizon.modules.forecasting.workflows.projection import ProjectionActivities
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory import api as inventory

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

TOO_MANY_QUERIES, NOT_ALLOWED, ACCESS_DENIED, FORGED, AUTHENTICATION = 202, 452, 497, 469, 516
SPIKE = (
    "INSERT INTO forecast (tenant_id, run_id, run_date, source, series_id, item_code, location_code, "
    "customer_code, channel_code, demand_type, period_start, lag, model, forecast, quantile_levels, quantiles) "
    "VALUES ({tenant:UUID}, {run:UUID}, today(), 's', 1, 'A', '', '', '', '', today(), 1, 'ets', 1, [], [])"
)


@dataclass
class Serving:
    clickhouse: ClickHouse
    identities: TenantIdentities
    admin: Credentials

    async def tenant(self) -> uuid.UUID:
        tenant_id = uuid.uuid4()
        await provision_tenant(self.clickhouse, self.admin, self.identities, tenant_id)
        return tenant_id

    async def count(self, tenant_id: uuid.UUID, sql: str, params: dict[str, Any] | None = None) -> int:
        rows = await self.clickhouse.query(await self.identities.reader(tenant_id), sql, params)
        return int(str(rows[0]["n"]))


@asynccontextmanager
async def serving() -> AsyncIterator[Serving]:
    settings = load_settings(local_database_role=ADMIN)
    clickhouse, identities, admin = (
        ClickHouse.from_settings(settings),
        TenantIdentities.from_settings(settings),
        admin_credentials(settings),
    )
    assert clickhouse is not None and identities is not None and admin is not None
    try:
        yield Serving(clickhouse, identities, admin)
    finally:
        await clickhouse.aclose()


def run_with_serving(scenario: Callable[[Serving], Awaitable[None]]) -> None:
    async def main() -> None:
        async with serving() as found:
            await scenario(found)

    asyncio.run(main())


async def write_as(serving_: Serving, tenant_id: uuid.UUID, rows_of: uuid.UUID | None = None) -> None:
    """One forecast row, inserted as `tenant_id`'s batch user, claiming to be of `rows_of` (its own by default)."""
    batch = await serving_.identities.batch(tenant_id)
    await serving_.clickhouse.execute(batch, SPIKE, {"tenant": rows_of or tenant_id, "run": uuid.uuid4()})


# ---- identities, row policies, profiles ------------------------------------------------------------------ #


def test_a_tenant_reader_sees_only_its_rows_without_a_filter(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, globex = await s.tenant(), await s.tenant()
        await write_as(s, acme)
        await write_as(s, globex)
        await write_as(s, globex)

        assert await s.count(acme, "SELECT count() AS n FROM forecast") == 1
        assert await s.count(globex, "SELECT count() AS n FROM forecast") == 2
        assert await s.count(acme, "SELECT count() AS n FROM forecast WHERE tenant_id = {t:UUID}", {"t": globex}) == 0

    run_with_serving(scenario)


def test_a_tenant_user_cannot_change_its_tenant_setting(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, globex = await s.tenant(), await s.tenant()
        for who in (await s.identities.reader(acme), await s.identities.batch(acme)):
            with pytest.raises(ClickHouseError) as refused:
                await s.clickhouse.query(
                    who, "SELECT count() FROM forecast SETTINGS SQL_tenant_id = {t:String}", {"t": str(globex)}
                )
            assert refused.value.code == NOT_ALLOWED

    run_with_serving(scenario)


def test_a_batch_user_writes_only_its_tenant_and_cannot_read_or_delete(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, globex = await s.tenant(), await s.tenant()
        batch, reader = await s.identities.batch(acme), await s.identities.reader(acme)

        with pytest.raises(ClickHouseError) as forged:
            await write_as(s, acme, rows_of=globex)
        with pytest.raises(ClickHouseError) as read:
            await s.clickhouse.query(batch, "SELECT count() FROM forecast")
        with pytest.raises(ClickHouseError) as deleted:
            await s.clickhouse.execute(batch, "ALTER TABLE forecast DELETE WHERE 1")
        with pytest.raises(ClickHouseError) as written:
            await s.clickhouse.execute(reader, SPIKE, {"tenant": acme, "run": uuid.uuid4()})

        assert (forged.value.code, read.value.code, deleted.value.code) == (FORGED, ACCESS_DENIED, ACCESS_DENIED)
        assert written.value.code in {ACCESS_DENIED, 164}  # 164: READONLY
        assert await s.count(globex, "SELECT count() AS n FROM forecast") == 0

    run_with_serving(scenario)


def test_a_wrong_password_reads_nothing(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme = await s.tenant()
        reader = await s.identities.reader(acme)

        with pytest.raises(ClickHouseError) as refused:
            await s.clickhouse.query(Credentials(reader.user, reader.password + "x"), "SELECT 1")

        assert refused.value.code == AUTHENTICATION

    run_with_serving(scenario)


def test_every_tenant_table_has_the_row_policy_and_refuses_other_tenants(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        # `support_keys` and the views are of support access.
        tables = await s.clickhouse.query(
            s.admin,
            "SELECT name, create_table_query AS ddl FROM system.tables WHERE database = {db:String} "
            "AND name NOT IN ('schema_migrations', 'support_keys') AND engine NOT IN ('Merge', 'View')",
            {"db": clickhouse_database},
        )
        merged = await s.clickhouse.query(  # each reads tables below, under their policies
            s.admin,
            "SELECT name, engine_full FROM system.tables WHERE database = {db:String} AND engine = 'Merge'",
            {"db": clickhouse_database},
        )
        policies = await s.clickhouse.query(
            s.admin,
            "SELECT table, short_name, is_restrictive, select_filter, apply_to_list FROM system.row_policies "
            "WHERE database = {db:String} AND NOT startsWith(short_name, {db:String} || '_support_')",
            {"db": clickhouse_database},
        )
        # Support's (test_support_numbers_isolation.py) are for its own two users, and widen nothing for a tenant's.
        supports = await s.clickhouse.query(
            s.admin,
            "SELECT DISTINCT arrayJoin(apply_to_list) AS name FROM system.row_policies "
            "WHERE database = {db:String} AND startsWith(short_name, {db:String} || '_support_')",
            {"db": clickhouse_database},
        )
        assert {str(row["name"]) for row in supports} == {
            f"{clickhouse_database}_support_{of}" for of in ("run", "plan")
        }
        roles = {f"{clickhouse_database}_reader", f"{clickhouse_database}_batch"}
        tenant_filter = "tenant_id = toUUID(getSetting('SQL_tenant_id'))"
        restrictive = {
            str(row["table"])
            for row in policies
            if row["is_restrictive"]
            and str(row["select_filter"]) == tenant_filter
            and set(row["apply_to_list"]) == roles  # type: ignore[call-overload]
        }
        widening = [  # a permissive policy that is not "every row", or not for the tenant roles alone
            row
            for row in policies
            if not row["is_restrictive"] and (str(row["select_filter"]) != "1" or set(row["apply_to_list"]) != roles)  # type: ignore[call-overload]
        ]

        assert {str(row["name"]) for row in tables} == {
            "forecast",
            "forecast_errors",
            "forecast_errors_by_code",
            "forecast_series",
            "forecast_series_by_code",
            "hierarchy_members",
            "history_series_by_code",
            "inventory_balance_snapshots",
            "inventory_balances",
            "inventory_policies",
            "plan_edits",
            "plan_edits_by_code",
            "plan_folds",
            "plan_folds_by_code",
            "demand_history",
            "snapshot_files",
        }
        assert {str(row["name"]): str(row["engine_full"]) for row in merged} == {
            f"{name}_all": f"Merge('{clickhouse_database}', '^{name}(_by_code)?$')"
            for name in ("forecast_errors", "plan_edits", "plan_folds")
        }
        for row in tables:
            name = str(row["name"])
            assert name in restrictive, name
            assert "CONSTRAINT own_tenant CHECK tenant_id = toUUID(getSetting('SQL_tenant_id'))" in str(row["ddl"]), (
                name
            )

        assert widening == []

    run_with_serving(scenario)


def test_readers_and_loaders_get_their_profiles_and_cannot_lift_them(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme = await s.tenant()
        reader, batch = await s.identities.reader(acme), await s.identities.batch(acme)
        get = (
            "SELECT getSetting('max_execution_time') AS time, getSetting('max_threads') AS threads, "
            "getSetting('max_concurrent_queries_for_user') AS queries, getSetting('priority') AS priority"
        )

        interactive = (await s.clickhouse.query(reader, get))[0]
        loading = (await s.clickhouse.query(batch, get))[0]

        assert {k: int(str(v)) for k, v in interactive.items()} == {
            "time": 10,
            "threads": 8,
            "queries": 20,
            "priority": 1,
        }
        assert {k: int(str(v)) for k, v in loading.items()} == {"time": 600, "threads": 4, "queries": 1, "priority": 10}
        for who, setting in ((reader, "max_execution_time = 60"), (batch, "max_threads = 32"), (batch, "priority = 0")):
            with pytest.raises(ClickHouseError) as lifted:
                await s.clickhouse.query(who, f"SELECT 1 SETTINGS {setting}")
            assert lifted.value.code == NOT_ALLOWED, setting

    run_with_serving(scenario)


def test_a_tenant_runs_one_load_at_a_time_and_another_tenant_is_not_held(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, globex = await s.tenant(), await s.tenant()
        acme_batch, globex_batch = await s.identities.batch(acme), await s.identities.batch(globex)

        async def slow(who: Credentials) -> object:
            return await s.clickhouse.query(who, "SELECT sleep(2) AS n")

        first = asyncio.create_task(slow(acme_batch))
        await asyncio.sleep(0.5)
        held, other = await asyncio.gather(slow(acme_batch), slow(globex_batch), return_exceptions=True)
        await first

        assert isinstance(held, ClickHouseError) and held.code == TOO_MANY_QUERIES
        assert not isinstance(other, BaseException)

    run_with_serving(scenario)


# ---- migrations ---------------------------------------------------------------------------------------------- #


def test_migrations_apply_in_order_once(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        again = await migrate(s.clickhouse, s.admin)
        applied = await s.clickhouse.query(s.admin, "SELECT name FROM schema_migrations ORDER BY name")

        assert again == []
        assert [row["name"] for row in applied] == sorted(path.name for path in MIGRATIONS.glob("*.sql"))

    run_with_serving(scenario)


def test_an_applied_migration_that_changed_is_refused(clickhouse_database: str, tmp_path: Path) -> None:
    for path in MIGRATIONS.glob("*.sql"):
        shutil.copy(path, tmp_path / path.name)
    first = sorted(tmp_path.glob("*.sql"))[0]
    first.write_text(first.read_text(encoding="utf-8") + "\n-- edited\n", encoding="utf-8")

    async def scenario(s: Serving) -> None:
        with pytest.raises(MigrationError, match=first.name):
            await migrate(s.clickhouse, s.admin, tmp_path)

    run_with_serving(scenario)


# ---- the load ------------------------------------------------------------------------------------------------ #


@dataclass
class Loading:
    serving: Serving
    work: UnitOfWork
    storage: ObjectStorage
    acme: TenantContext
    snapshot: Any
    tenants: list[TenantContext]

    async def completed_run(self, snapshot: Any | None = None) -> uuid.UUID:
        run_id, digest = await produced(self.work, self.storage, self.acme, manifest((snapshot or self.snapshot).id))
        await runs.complete_run(self.work, self.acme, run_id, digest, actor=ACTOR)
        return run_id

    async def project(self, run_id: uuid.UUID, tenant: TenantContext | None = None) -> Any:  # noqa: ANN401
        s = self.serving
        return await forecasting.project_run(
            self.work, self.storage, s.clickhouse, s.identities, tenant or self.acme, run_id
        )

    async def rows(self, sql: str, params: dict[str, Any], tenant: TenantContext | None = None) -> int:
        return await self.serving.count((tenant or self.acme).tenant_id, sql, params)


def with_loading(tenants: list[TenantContext], scenario: Callable[[Loading], Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        async with serving() as s, runtime(WORKER) as (work, storage):
            await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
            await scenario(Loading(s, work, storage, acme, snapshot, tenants))

    asyncio.run(main())


async def lake_rows(storage: ObjectStorage, tenant: TenantContext, run_id: uuid.UUID) -> int:
    lake = TenantLake(storage, tenant)
    return (await lake.table_manifest(lake.layout.forecast_run_table(run_id, "forecast"))).rows


def test_loading_a_run_twice_gives_its_rows_once(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading) -> None:
        run_id = await x.completed_run()
        first = await x.project(run_id)
        again = await x.project(run_id)
        forecast = await x.rows("SELECT count() AS n FROM forecast WHERE run_id = {r:UUID}", {"r": run_id})
        history_ = await x.rows(
            "SELECT count() AS n FROM demand_history WHERE source IN "
            "(SELECT source FROM snapshot_files WHERE snapshot_id = {s:UUID})",
            {"s": x.snapshot.id},
        )

        assert first == again
        errors = await x.rows("SELECT count() AS n FROM forecast_errors_all WHERE run_id = {r:UUID}", {"r": run_id})
        assert errors == 3  # one row per series
        assert forecast == first.forecast_rows == await lake_rows(x.storage, x.acme, run_id)
        assert history_ == first.history_rows == x.snapshot.rows
        assert first.history_files == len(x.snapshot.files)

    with_loading(tenants, scenario)


def test_a_load_retried_after_a_lost_answer_inserts_nothing_twice(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(x: Loading) -> None:
        run_id = await x.completed_run()
        real_insert, real_query = ClickHouse.insert, ClickHouse.query
        lost: list[str] = []
        forgotten: list[str] = []

        async def insert_then_lose(self: ClickHouse, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            await real_insert(self, *args, **kwargs)
            if not lost:
                lost.append("answer")
                raise ClickHouseError(UNREACHABLE, "ReadTimeout")  # the insert ran; its answer was lost

        async def forgetful(self: ClickHouse, who: Credentials, sql: str, *args: Any) -> Any:  # noqa: ANN401
            if sql.startswith("SELECT source, count()") and sql not in forgotten:  # each table's count before the
                forgotten.append(sql)  # load: as if nothing were there, so every part is sent again
                return []
            return await real_query(self, who, sql, *args)

        monkeypatch.setattr(ClickHouse, "insert", insert_then_lose)
        with pytest.raises(ClickHouseError):
            await x.project(run_id)
        monkeypatch.setattr(ClickHouse, "insert", real_insert)
        monkeypatch.setattr(ClickHouse, "query", forgetful)
        loaded = await x.project(run_id)  # resends everything: the deduplication token drops what was there
        monkeypatch.setattr(ClickHouse, "query", real_query)

        assert await x.rows("SELECT count() AS n FROM forecast WHERE run_id = {r:UUID}", {"r": run_id}) == (
            loaded.forecast_rows
        )

    with_loading(tenants, scenario)


def test_a_load_with_missing_rows_fails_and_says_which_run(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(x: Loading) -> None:
        run_id = await x.completed_run()
        real = TenantLake.table_manifest

        async def one_more(self: TenantLake, prefix: Any) -> TableManifest:  # noqa: ANN401
            found = await real(self, prefix)
            parts = tuple(TablePart(part.name, part.rows + 1, part.sha256) for part in found.parts)
            return TableManifest(found.rows + len(parts), parts)

        monkeypatch.setattr(TenantLake, "table_manifest", one_more)
        with pytest.raises(forecasting.ProjectionMismatch, match=str(run_id)):
            await x.project(run_id)
        async with x.work.transaction(x.acme) as connection:
            assert await forecasting_loaded(connection, run_id) is None  # not recorded: publication still waits

    with_loading(tenants, scenario)


async def forecasting_loaded(connection: Any, run_id: uuid.UUID) -> Any:  # noqa: ANN401
    from horizon.modules.forecasting.infrastructure.projections_table import get_loaded  # noqa: PLC0415

    return await get_loaded(connection, run_id)


def test_a_forecast_and_its_history_share_series_and_months_are_projected_once(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading) -> None:
        first = await x.completed_run()
        await x.project(first)
        later = await committed(x.acme, b"sku,week,qty\nA," + str(week(WEEKS)).encode() + b",21\n")
        second = await x.completed_run(later)
        await x.project(second)
        unmatched = await x.rows(
            "SELECT count() AS n FROM forecast WHERE run_id = {r:UUID} AND series_id NOT IN "
            "(SELECT series_id FROM demand_history)",
            {"r": second},
        )
        stored = await x.rows("SELECT count() AS n FROM demand_history", {})
        files = {f.file.sha256: f.file.rows for f in [*x.snapshot.files, *later.files]}

        assert unmatched == 0
        assert stored == sum(files.values())  # a month kept by the later snapshot is stored once
        assert len(files) < len(x.snapshot.files) + len(later.files)

    with_loading(tenants, scenario)


def test_another_tenant_cannot_read_or_load_a_projection(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading) -> None:
        run_id = await x.completed_run()
        await x.project(run_id)
        globex = await new_tenant(x.tenants, "globex")
        await provision_tenant(x.serving.clickhouse, x.serving.admin, x.serving.identities, globex.tenant_id)

        seen = await x.rows("SELECT count() AS n FROM forecast WHERE run_id = {r:UUID}", {"r": run_id}, globex)
        with pytest.raises(forecasting.RunNotFound):
            await x.project(run_id, globex)

        assert seen == 0

    with_loading(tenants, scenario)


# ---- publication ---------------------------------------------------------------------------------------------- #


def test_the_pointer_moves_only_after_the_runs_projection_is_loaded(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading) -> None:
        run_id = await x.completed_run()
        waits = [forecasting.projection_ready(x.work)]

        with pytest.raises(forecasting.ProjectionsNotReady):
            await runs.publish_run(x.work, x.acme, run_id, actor=ACTOR, projections=waits)
        assert await forecasting.published_run(x.work, x.acme, "default") is None
        await x.project(run_id)

        assert await runs.publish_run(x.work, x.acme, run_id, actor=ACTOR, projections=waits)
        assert (await forecasting.published_run(x.work, x.acme, "default")).id == run_id  # type: ignore[union-attr]

    with_loading(tenants, scenario)


def projected_workflow(
    tenants: list[TenantContext],
    scenario: Callable[[Loading, Any, str], Awaitable[None]],
    *,
    provisioned: bool = True,
) -> None:
    """The run workflow with publication waiting for projections, and a worker of the projection queue."""
    queue = f"test-forecast-{uuid.uuid4().hex[:8]}"

    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        client = await connect(load_settings())
        async with serving() as s, runtime(WORKER) as (work, storage):
            if provisioned:
                await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
            made = ForecastActivities(work, storage, "test", [forecasting.projection_ready(work)])
            loads = ProjectionActivities(work, storage, s.clickhouse, s.identities)
            interceptors = [TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))]
            steps = [made.register, made.verify, made.complete, made.projections, made.publish, made.end]
            async with (
                Worker(
                    client,
                    task_queue=queue,
                    workflows=list(forecasting.WORKFLOWS),
                    activities=steps,
                    interceptors=interceptors,
                ),
                Worker(
                    client,
                    task_queue=queue + COMPUTE,
                    activities=[made.compute, inventory.InventoryActivities(work, storage).segment],
                    interceptors=interceptors,
                ),
                Worker(
                    client,
                    task_queue=forecasting.PROJECTION_TASK_QUEUE,
                    activities=[loads.project],
                    interceptors=interceptors,
                ),
            ):
                await scenario(Loading(s, work, storage, acme, snapshot, tenants), client, queue)

    asyncio.run(main())


def test_a_run_is_loaded_then_published_by_its_workflow(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, client: Any, queue: str) -> None:  # noqa: ANN401
        run_id = await forecasting.start_forecast_run(
            client,
            grants(),
            StartedRuns.in_postgres(x.work),
            x.acme,
            manifest(x.snapshot.id),
            place(),
            task_queue=queue,
            compute_queue=queue + COMPUTE,
        )
        handle = client.get_workflow_handle(workflow_id(str(x.acme.tenant_id), forecasting.RUN_KIND, str(run_id)))

        assert await handle.result() is True
        assert (await forecasting.published_run(x.work, x.acme, "default")).id == run_id  # type: ignore[union-attr]
        assert await x.rows("SELECT count() AS n FROM forecast WHERE run_id = {r:UUID}", {"r": run_id}) == (
            await lake_rows(x.storage, x.acme, run_id)
        )

    projected_workflow(tenants, scenario)


def test_a_failed_load_leaves_the_pointer_where_it_was(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, client: Any, queue: str) -> None:  # noqa: ANN401
        run_id = await forecasting.start_forecast_run(
            client,
            grants(),
            StartedRuns.in_postgres(x.work),
            x.acme,
            manifest(x.snapshot.id),
            place(),
            task_queue=queue,
            compute_queue=queue + COMPUTE,
        )
        handle = client.get_workflow_handle(workflow_id(str(x.acme.tenant_id), forecasting.RUN_KIND, str(run_id)))

        with pytest.raises(WorkflowFailureError) as failed:
            await handle.result()  # the tenant has no ClickHouse users: the load cannot sign in

        assert failed.value.cause.cause.type == "clickhouse"  # type: ignore[union-attr]
        assert (await forecasting.get_run(x.work, x.acme, run_id)).status == "completed"
        assert await forecasting.published_run(x.work, x.acme, "default") is None

    projected_workflow(tenants, scenario, provisioned=False)


def test_rows_the_lake_does_not_list_stop_the_load(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading) -> None:
        run_id = await x.completed_run()
        batch = await x.serving.identities.batch(x.acme.tenant_id)
        await x.serving.clickhouse.execute(batch, SPIKE, {"tenant": x.acme.tenant_id, "run": run_id})

        with pytest.raises(forecasting.ProjectionMismatch, match="does not list"):
            await x.project(run_id)

    with_loading(tenants, scenario)


def test_a_file_listed_twice_in_a_snapshot_is_loaded_and_counted_once(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(x: Loading) -> None:
        run_id = await x.completed_run()
        real = ingestion.get_snapshot

        async def doubled(*args: Any) -> Any:  # noqa: ANN401
            found = await real(*args)
            return replace(found, files=(*found.files, found.files[0]))

        monkeypatch.setattr(ingestion, "get_snapshot", doubled)
        loaded = await x.project(run_id)

        assert loaded.history_rows == x.snapshot.rows and loaded.history_files == len(x.snapshot.files)

    with_loading(tenants, scenario)


def test_a_rotation_accepts_both_passwords_until_the_previous_is_retired(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme = await s.tenant()  # version 1
        old = await s.identities.reader(acme)
        rotated = TenantIdentities(s.identities._keys, s.identities._key_ref, 2)  # noqa: SLF001
        new = await rotated.reader(acme)

        await provision_tenant(s.clickhouse, s.admin, rotated, acme)
        both = [await s.clickhouse.query(who, "SELECT 1 AS n") for who in (old, new)]
        await provision_tenant(s.clickhouse, s.admin, rotated, acme, keep_previous=False)
        with pytest.raises(ClickHouseError) as retired:
            await s.clickhouse.query(old, "SELECT 1")

        assert both == [[{"n": 1}], [{"n": 1}]] and retired.value.code == AUTHENTICATION
        assert await s.clickhouse.query(new, "SELECT 1 AS n") == [{"n": 1}]

    run_with_serving(scenario)


def test_a_rotation_covers_what_makes_tenant_users(clickhouse_database: str) -> None:
    """`admin clickhouse-identities`, whose two passes a worker of either version goes through."""

    async def scenario(s: Serving) -> None:
        settings = load_settings(local_database_role=ADMIN)
        await admin._provision(settings, [])  # noqa: SLF001 - the command's work
        newer = settings.model_copy(update={"ch_password_version": 2})
        rotated = TenantIdentities.from_settings(newer)
        assert rotated is not None
        acme, globex = uuid.uuid4(), uuid.uuid4()

        await admin._provision(newer, [])  # noqa: SLF001
        await create_tenant_users(s.clickhouse, s.identities, acme)  # a worker that still has the version before
        await create_tenant_users(s.clickhouse, rotated, globex)
        for identities in (s.identities, rotated):  # a tenant made meanwhile is read by both
            assert await s.clickhouse.query(await identities.reader(globex), "SELECT 1 AS n") == [{"n": 1}]

        await admin._provision(newer, [acme, globex], keep_previous=False)  # noqa: SLF001
        with pytest.raises(ClickHouseError) as retired:
            await create_tenant_users(s.clickhouse, s.identities, uuid.uuid4())
        assert retired.value.code == AUTHENTICATION
        for tenant in (acme, globex):
            assert await s.clickhouse.query(await rotated.reader(tenant), "SELECT 1 AS n") == [{"n": 1}]

    run_with_serving(scenario)


def test_strings_reach_clickhouse_as_they_are(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme = await s.tenant()
        reader = await s.identities.reader(acme)
        for value in ["a\\b", "tab\there", "new\nline", "q'uote", "\\N", "x\\'y"]:
            rows = await s.clickhouse.query(
                reader, "SELECT {s:String} AS s, {a:Array(String)} AS a", {"s": value, "a": [value]}
            )
            assert rows == [{"s": value, "a": [value]}], repr(value)

    run_with_serving(scenario)


# ---- what makes the users of tenants (issue #608, ADR-0031) ------------------------------------------------ #

DIGEST = hashlib.sha256(b"synthetic").hexdigest()


async def tables_of_tenants(s: Serving, database: str) -> list[str]:
    rows = await s.clickhouse.query(
        s.admin,
        "SELECT DISTINCT table FROM system.grants WHERE role_name = {role:String} AND access_type = 'SELECT'",
        {"role": f"{database}_reader"},
    )
    assert len(rows) > 5
    return [str(row["table"]) for row in rows]


def test_what_makes_tenant_users_changes_none(clickhouse_database: str) -> None:
    db = clickhouse_database

    async def scenario(s: Serving) -> None:
        await ensure_service_users(s.clickhouse, s.admin, s.identities)
        maker = await s.identities.tenant_users(db)
        acme = uuid.uuid4()
        for _ in range(2):  # a repeat finds what is there
            await create_tenant_users(s.clickhouse, s.identities, acme)
        await write_as(s, acme)
        assert await s.count(acme, "SELECT count() AS n FROM forecast") == 1

        # They are what the administrator makes: the same settings, roles and way to sign in.
        async def shown(tenant: uuid.UUID) -> list[str]:
            made = []
            for name in (reader_name(tenant), batch_name(tenant)):
                for what in (f"SHOW CREATE USER {name}", f"SHOW GRANTS FOR {name}"):
                    rows = await s.clickhouse.query(s.admin, what)
                    made += [str(value) for row in rows for value in row.values()]
            return [line.replace(tenant.hex, "T").replace(str(tenant), "T") for line in made]

        assert await shown(acme) == await shown(await s.tenant())

        # It sees no row of any table, also when it names the tenant, although it may give the role that reads them.
        for table in await tables_of_tenants(s, db):
            for setting in ("", f" SETTINGS SQL_tenant_id = '{acme}'"):
                sql = f"SELECT count() AS n FROM {table}{setting}"  # noqa: S608 - from the catalog
                assert await s.clickhouse.query(maker, sql) == [{"n": 0}], table

        for refused in (
            f"ALTER USER {reader_name(acme)} IDENTIFIED WITH sha256_hash BY '{DIGEST}'",
            f"ALTER USER {reader_name(acme)} ADD IDENTIFIED WITH sha256_hash BY '{DIGEST}'",
            f"ALTER USER {reader_name(acme)} SETTINGS SQL_tenant_id = '{uuid.uuid4()}'",
            f"ALTER USER {reader_name(acme)} RENAME TO t_{uuid.uuid4().hex}",
            f"CREATE USER OR REPLACE {reader_name(acme)} IDENTIFIED WITH sha256_hash BY '{DIGEST}'",
            f"DROP USER {reader_name(acme)}",
            f"SET DEFAULT ROLE NONE TO {reader_name(acme)}",
            f"ALTER USER {s.admin.user} IDENTIFIED WITH sha256_hash BY '{DIGEST}'",
            f"ALTER USER {db}_retention IDENTIFIED WITH sha256_hash BY '{DIGEST}'",
            f"ALTER USER {db}_tenant_users SETTINGS max_threads = 1",
            f"CREATE USER other_{db} IDENTIFIED WITH sha256_hash BY '{DIGEST}'",
            f"GRANT {db}_retention TO {reader_name(acme)}",
            f"GRANT {db}_tenant_users TO {reader_name(acme)}",
            f"GRANT ALTER DELETE ON {db}.forecast TO {reader_name(acme)}",
            f"GRANT SELECT ON {db}.schema_migrations TO {reader_name(acme)}",
            f"CREATE ROLE {db}_other",
            f"DROP ROW POLICY {db}_tenant_users_see_nothing ON {db}.*",
            f"DROP ROW POLICY {db}_own_name ON {db}.*",
            f"ALTER ROW POLICY {db}_own_name ON {db}.* USING 1",
            f"CREATE ROW POLICY {db}_mine ON {db}.* USING 1 TO ALL",
            "DROP TABLE forecast",
            "TRUNCATE TABLE forecast",
            "ALTER TABLE forecast DELETE WHERE 1",
            "CREATE TABLE other (n UInt8) ENGINE = MergeTree ORDER BY n",
            "SELECT * FROM schema_migrations",
            "SELECT name FROM system.users",
        ):
            with pytest.raises(ClickHouseError) as denied:
                await s.clickhouse.execute(maker, refused)
            assert denied.value.name == "ACCESS_DENIED", refused

        # What ClickHouse cannot limit by name, and ADR-0031 says: it gives a tenant's role to any user and takes one
        # away. When this fails, ClickHouse can: tighten the grant.
        for allowed in (
            f"GRANT {db}_reader TO {db}_retention",
            f"REVOKE {db}_reader FROM {db}_retention",
            f"REVOKE {db}_reader FROM {reader_name(acme)}",
            f"GRANT {db}_reader TO {reader_name(acme)}",
        ):
            await s.clickhouse.execute(maker, allowed)

    run_with_serving(scenario)


def test_a_user_reads_only_under_the_name_of_its_tenant(clickhouse_database: str) -> None:
    """Whoever may make users names any tenant in their setting. The name decides: any other reads nothing."""
    db = clickhouse_database

    async def scenario(s: Serving) -> None:
        await ensure_service_users(s.clickhouse, s.admin, s.identities)
        maker = await s.identities.tenant_users(db)
        acme = await s.tenant()
        batch = await s.identities.batch(acme)
        tables = await tables_of_tenants(s, db)
        merged = await s.clickhouse.query(
            s.admin, "SELECT name FROM system.tables WHERE database = {db:String} AND engine = 'Merge'", {"db": db}
        )
        for table in set(tables) - {str(row["name"]) for row in merged}:  # those show the rows of others
            sql = f"INSERT INTO {table} (tenant_id) VALUES ({{of:UUID}})"  # noqa: S608 - from the catalog
            await s.clickhouse.execute(batch, sql, {"of": acme})

        planted = {
            "of nobody": (f"t_{uuid.uuid4().hex}", f"{db}_reader"),
            "both roles": (f"t_{uuid.uuid4().hex}", f"{db}_reader, {db}_batch"),
            "a longer name": (f"t_{acme.hex}_x", f"{db}_reader"),
            "a longer batch name": (f"t_{acme.hex}_batch_x", f"{db}_reader"),
        }
        for name, roles in planted.values():
            await s.clickhouse.execute(
                maker,
                f"CREATE USER {name} IDENTIFIED WITH sha256_hash BY '{DIGEST}' DEFAULT ROLE {roles} "
                f"SETTINGS SQL_tenant_id = '{acme}'",
            )
        # And a user that is there already and is given the role: the maker itself cannot be, retention can.
        await s.clickhouse.execute(maker, f"GRANT {db}_reader TO {db}_retention")

        async def seen(who: Credentials, table: str, role: str | None = None) -> int:
            settings = f" SETTINGS SQL_tenant_id = '{acme}'"
            sql = f"SELECT count() AS n FROM {table}{settings}"  # noqa: S608 - from the catalog
            rows = await (s.clickhouse.query(who, sql) if role is None else _with_role(s, who, sql, role))
            return int(str(rows[0]["n"]))

        async def reached() -> list[tuple[str, str]]:
            found = []
            for table in tables:
                for what, (name, _) in planted.items():
                    who = Credentials(name, "synthetic")
                    held = [None, f"{db}_reader"]  # the other role alone reads nothing: it only inserts
                    found += [(what, table) for role in held if await seen(who, table, role)]
                if await seen(await s.identities.retention(db), table, f"{db}_reader"):
                    found.append(("retention", table))
            return found

        reader = await s.identities.reader(acme)
        for table in tables:  # its own setting is fixed, so it names no other
            rows = await s.clickhouse.query(reader, f"SELECT count() AS n FROM {table}")  # noqa: S608 - the catalog
            assert int(str(rows[0]["n"])) > 0, table
        assert await reached() == []

        # The same without the policy: these users would read everything.
        await s.clickhouse.execute(s.admin, f"DROP ROW POLICY {db}_own_name ON {db}.*")
        open_ = await reached()
        assert {what for what, _ in open_} == {*planted, "retention"} and {table for _, table in open_} == set(tables)

    run_with_serving(scenario)


async def _with_role(s: Serving, who: Credentials, sql: str, role: str) -> list[dict[str, Any]]:
    """The rows of `sql` with `role` alone active, which ClickHouse's HTTP interface takes with the request."""
    settings = load_settings()
    assert settings.ch_url is not None
    async with httpx.AsyncClient(base_url=settings.ch_url) as http:
        answer = await http.post(
            "/",
            params={"database": s.clickhouse.database, "role": role},
            content=f"{sql} FORMAT JSONEachRow",
            headers={"X-ClickHouse-User": who.user, "X-ClickHouse-Key": who.password},
        )
    assert answer.status_code == 200, answer.text
    return [json.loads(line) for line in answer.text.splitlines()]


def test_the_name_costs_a_read_nothing(clickhouse_database: str) -> None:
    """The condition has no column, so a read by primary key opens the same rows with it and without it."""

    async def scenario(s: Serving) -> None:
        acme = await s.tenant()
        run = uuid.uuid4()
        await s.clickhouse.execute(
            await s.identities.batch(acme),
            "INSERT INTO forecast (tenant_id, run_id, run_date, series_id) "
            "SELECT {tenant:UUID}, {run:UUID}, toDate('2026-12-01'), number FROM numbers(200000)",
            {"tenant": acme, "run": run},
        )
        await s.clickhouse.execute(s.admin, "OPTIMIZE TABLE forecast FINAL")
        reader = await s.identities.reader(acme)

        async def granules() -> list[str]:
            sql = "EXPLAIN ESTIMATE SELECT count() FROM forecast WHERE run_id = {run:UUID} AND series_id < 1000"
            rows = await s.clickhouse.query(reader, sql, {"run": run})
            return [str(row["rows"]) for row in rows]

        named = await granules()
        await s.clickhouse.execute(
            s.admin, f"DROP ROW POLICY {clickhouse_database}_own_name ON {clickhouse_database}.*"
        )
        assert named == await granules() and 0 < int(named[0]) < 50_000

    run_with_serving(scenario)


def test_the_user_that_the_provisioner_had_is_gone(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        for table in ("users", "roles", "row_policies"):
            sql = f"SELECT count() AS n FROM system.{table} WHERE startsWith(name, {{old:String}})"  # noqa: S608
            rows = await s.clickhouse.query(s.admin, sql, {"old": f"{clickhouse_database}_provisioner"})
            assert rows == [{"n": 0}], table

    run_with_serving(scenario)


SUPPORT_USERS = ("support", "support_plan", "support_run", "support_writer")  # with those whose rights the views have


def test_the_migration_makes_the_users_that_are_no_tenants(
    migrated: str, clickhouse_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def names(s: Serving) -> None:
        rows = await s.clickhouse.query(
            s.admin,
            "SELECT name FROM system.users WHERE startsWith(name, {db:String}) ORDER BY name",
            {"db": clickhouse_database},
        )
        assert [row["name"] for row in rows] == [
            f"{clickhouse_database}_{of}" for of in ("retention", *SUPPORT_USERS, "tenant_users")
        ]
        # Both sign in, each with its own password.
        database = clickhouse_database
        for credentials in (await s.identities.retention(database), await s.identities.tenant_users(database)):
            assert await s.clickhouse.query(credentials, "SELECT 1 AS n") == [{"n": 1}]

    for _ in range(2):
        assert clickhouse_migrate.main([]) == 0
        run_with_serving(names)

    async def no_key_service(*_: object) -> str:
        raise AssertionError("every deploy would need the key service")

    monkeypatch.setattr(TenantIdentities, "_credentials", no_key_service)
    assert clickhouse_migrate.main([]) == 0  # both are there, so no password is derived


def test_a_deploy_asks_for_the_two_users(
    migrated: str, clickhouse_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = clickhouse_migrate.load_settings
    monkeypatch.setattr(
        clickhouse_migrate,
        "load_settings",
        lambda **role: load(**role).model_copy(update={"environment": "production"}),
    )

    async def count(s: Serving, users: int) -> None:
        sql = "SELECT count() AS n FROM system.users WHERE startsWith(name, {db:String})"
        assert await s.clickhouse.query(s.admin, sql, {"db": clickhouse_database}) == [{"n": users}]

    # Those of support access are always made.
    for arguments, users in (([], 4), (["--service-users"], 6)):  # the chart asks where the provisioner is on
        assert clickhouse_migrate.main(arguments) == 0
        run_with_serving(partial(count, users=users))
