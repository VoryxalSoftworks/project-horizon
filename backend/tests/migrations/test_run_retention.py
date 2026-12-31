"""Retention of forecast runs (issue #463): 400 days after they ended, those that nothing holds go from PostgreSQL,
ClickHouse and the lake. On throwaway databases, buckets' prefixes and tenants. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from local_database import Connect, connect_as
from retention_support import Past, with_past
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from temporalio.worker import Worker
from test_clickhouse_projections import SPIKE, Loading, run_with_serving
from test_forecast_runs import ACTOR
from test_ingestion import grants, new_tenant
from test_projection_retention import events, forecast_rows, with_retention

from horizon.core.clickhouse import UNREACHABLE, ClickHouse, ClickHouseError, provision_tenant
from horizon.core.db_roles import ADMIN, OWNER
from horizon.core.lake import TenantLake
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import run_retention
from horizon.modules.forecasting.application.pins import pin_published_run_in
from horizon.modules.forecasting.application.run_retention import Expired, expire_runs, preview_runs
from horizon.modules.forecasting.domain.run_retention import RUN_RETENTION_KIND
from horizon.modules.forecasting.domain.runs import RUN_LIFETIME
from horizon.modules.forecasting.workflows.projection import ProjectionActivities
from horizon.modules.forecasting.workflows.retention_starter import start_due_run_retention
from horizon.modules.planning.application import plan_retention

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


async def aged(run_id: uuid.UUID, database: str, days: int = 401) -> None:
    """The run ended so many days ago."""
    admin = await connect_as(ADMIN, database)
    try:
        await admin.execute(
            "UPDATE forecasting.runs SET created_at = now() - ($2 + 1) * interval '1 day', "
            "finished_at = now() - $2 * interval '1 day' WHERE id = $1",
            run_id,
            days,
        )
    finally:
        await admin.close()


async def later(database: str, days: int = 8) -> None:
    """So many days pass for the records of what was deleted."""
    admin = await connect_as(ADMIN, database)
    try:
        await admin.execute("UPDATE forecasting.expired_runs SET expired_at = expired_at - $1 * interval '1 day'", days)
    finally:
        await admin.close()


async def expire(x: Loading) -> Expired:
    s = x.serving
    return await expire_runs(
        x.work,
        x.storage,
        s.clickhouse,
        await s.identities.reader(x.acme.tenant_id),
        await s.identities.retention(s.clickhouse.database),
        x.acme,
        clock=datetime.now(UTC),
        actor=ACTOR,
    )


async def files(x: Loading, run_id: uuid.UUID) -> int:
    lake = TenantLake(x.storage, x.acme)
    return len(await lake.list_keys(lake.layout.forecast_run(run_id)))


async def errors(x: Loading, run_id: uuid.UUID) -> int:
    return await x.rows("SELECT count() AS n FROM forecast_errors_all WHERE run_id = {r:UUID}", {"r": run_id})


async def closed(x: Loading) -> list[bool]:
    async with x.work.transaction(x.acme) as connection:
        found = await connection.execute(text("SELECT closed_at IS NOT NULL FROM forecasting.expired_runs"))
        return [bool(row[0]) for row in found]


def test_a_run_past_400_days_that_nothing_holds_is_deleted(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        old, kept = await x.completed_run(), await x.completed_run()
        for run_id in (old, kept):
            await x.project(run_id)
        s = x.serving
        globex = await new_tenant(x.tenants, "globex")
        await provision_tenant(s.clickhouse, s.admin, s.identities, globex.tenant_id)
        await s.clickhouse.execute(
            await s.identities.batch(globex.tenant_id), SPIKE, {"tenant": globex.tenant_id, "run": old}
        )
        # As a run that was loaded again by code.
        series = ("forecast_series", "forecast_series_by_code", "history_series_by_code")
        for table in series:
            await s.clickhouse.execute(
                await s.identities.batch(x.acme.tenant_id),
                f"INSERT INTO {table} (tenant_id, run_id) SELECT {{t:UUID}}, {{r:UUID}}",  # noqa: S608
                {"t": x.acme.tenant_id, "r": old},
            )
        await aged(old, migrated)
        await aged(kept, migrated, days=399)
        stored, rows = await files(x, old), await forecast_rows(x, old) + await errors(x, old) + len(series)
        kept_files, kept_rows = await files(x, kept), await forecast_rows(x, kept)
        assert stored and rows and kept_files and kept_rows

        done = await expire(x)

        assert done == Expired(1, 0)
        assert (await files(x, old), await forecast_rows(x, old), await errors(x, old)) == (0, 0, 0)
        assert (await files(x, kept), await forecast_rows(x, kept)) == (kept_files, kept_rows)
        for table in series:
            left = f"SELECT count() AS n FROM {table} WHERE run_id = {{r:UUID}}"  # noqa: S608
            assert await x.rows(left, {"r": old}) == 0, table
        assert await forecast_rows(x, old, globex) == 1  # another tenant's rows of the same id
        with pytest.raises(forecasting.RunNotFound):
            await forecasting.get_run(x.work, x.acme, old)
        assert (await forecasting.get_run(x.work, x.acme, kept)).id == kept
        assert await events(api, x, "forecast_run.expired") == [{"runs": 1, "waiting": 0}]
        assert await events(api, x, "forecast_run.purged") == [
            {"runs": 1, "clickhouse_rows": rows, "files": stored, "closed": 0}
        ]

    with_retention(tenants, scenario)


def test_a_late_write_is_deleted_by_the_second_look(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        old = await x.completed_run()
        await aged(old, migrated)
        await expire(x)
        s = x.serving
        await s.clickhouse.execute(
            await s.identities.batch(x.acme.tenant_id), SPIKE, {"tenant": x.acme.tenant_id, "run": old}
        )
        assert await closed(x) == [False]

        await expire(x)
        assert await forecast_rows(x, old) == 0 and await closed(x) == [False]  # empty, and too early to say so
        await later(migrated)
        await expire(x)
        assert await closed(x) == [True]
        await expire(x)

        # Every pass is audited, also one that found nothing to delete.
        assert [e["runs"] for e in await events(api, x, "forecast_run.expired")] == [1, 0, 0, 0]
        purged = await events(api, x, "forecast_run.purged")
        assert [(e["runs"], e["clickhouse_rows"], e["closed"]) for e in purged] == [(1, 0, 0), (1, 1, 0), (0, 0, 1)]

    with_retention(tenants, scenario)


@pytest.mark.parametrize("stop", ["clickhouse", "lake", "end"])
def test_a_pass_stopped_at_each_step_finishes_later(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        old = await x.completed_run()
        await x.project(old)
        await aged(old, migrated)

        async def stopped(*_: object, **__: object) -> Any:  # noqa: ANN401
            raise ClickHouseError(UNREACHABLE, "ConnectError")

        with monkeypatch.context() as patched:
            if stop == "clickhouse":
                patched.setattr(ClickHouse, "execute", stopped)
            elif stop == "lake":
                patched.setattr(TenantLake, "delete_keys", stopped)
            else:
                patched.setattr(run_retention, "_finish", stopped)
            with pytest.raises(ClickHouseError):
                await expire(x)
        with pytest.raises(forecasting.RunNotFound):  # nobody sees a run that is half gone
            await forecasting.get_run(x.work, x.acme, old)
        assert await closed(x) == [False]

        assert await expire(x) == Expired(0, 0)
        assert (await files(x, old), await forecast_rows(x, old), await errors(x, old)) == (0, 0, 0)
        await later(migrated)
        await expire(x)
        assert await closed(x) == [True]

    with_retention(tenants, scenario)


def test_the_scheduler_starts_the_weekly_pass(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        old = await x.completed_run()
        await aged(old, migrated)
        s, client = x.serving, await connect_temporal(load_settings())
        activities = ProjectionActivities(x.work, x.storage, s.clickhouse, s.identities)
        async with Worker(
            client,
            task_queue=forecasting.PROJECTION_TASK_QUEUE,
            workflows=list(forecasting.PROJECTION_WORKFLOWS),
            activities=[activities.project, activities.redrive, activities.prune, activities.expire],
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(x.work))],
        ):
            due = datetime.now(UTC)
            starting = (client, grants(), StartedRuns.in_postgres(api), x.acme, due, due)
            following = await start_due_run_retention(*starting)
            assert await start_due_run_retention(*starting) == following  # the same week: nothing new
            workflow_id = f"t-{x.acme.tenant_id}:{RUN_RETENTION_KIND}:{due.date().isoformat()}"
            assert await client.get_workflow_handle(workflow_id).result() == 1

        assert (following.weekday(), following.hour) == (6, 5) and due < following <= due + timedelta(days=7)
        assert await files(x, old) == 0

    with_retention(tenants, scenario)


# The rule, in the database alone.


def test_what_holds_a_run(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        held = {name: await x.run(401) for name in ("published", "plan", "draft", "export", "running_run")}
        await x.publish(held["published"])
        await x.plan(held["plan"], 10, "superseded")
        await x.plan(held["draft"], 500, "draft")
        await x.export(held["export"], 1)
        await x.run(0.1, "running", stability={"previous_run": str(held["running_run"]), "margin": 0.1})
        young = await x.run(399)
        due = [await x.run(days, status) for days, status in ((410, "completed"), (409, "failed"), (408, "cancelled"))]
        await x.export(due[0], -1)  # expired
        lost = await x.run(401, "running")  # it never ended
        just = await x.run(400.2, "running")  # its longest life ended less than 400 days ago
        await x.run(2, "running", stability={"previous_run": str(due[1]), "margin": 0.1})  # lost too: holds nothing

        found = {one.run_id: one.held_by for one in await preview_runs(x.api, x.acme)}
        expected = {
            held["published"]: "published",
            held["plan"]: "plan",
            held["draft"]: "plan",
            held["export"]: "export",
            held["running_run"]: "running_run",
            **dict.fromkeys([*due, lost]),
        }
        assert found == expected

        before = await x.runs()
        assert await x.expire_runs() == (4, 0)
        assert before - await x.runs() == {run_id for run_id, by in expected.items() if by is None}
        assert {young, just} <= await x.runs()

    with_past(tenants, migrated, scenario)


def test_a_hold_stops_everything(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        old = await x.run(500)
        await x.hold()
        assert [one.held_by for one in await preview_runs(x.api, x.acme)] == ["hold"]
        assert await x.expire_runs() == (0, 0)
        assert await x.runs() == {old}

    with_past(tenants, migrated, scenario)


def test_another_tenants_runs_stay(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        globex = await new_tenant(tenants, "globex")
        mine = await x.run(500)
        await x.admin.execute("SET session_replication_role = replica")  # the snapshot is acme's
        theirs = await x.run(500, tenant=globex)
        assert [one.run_id for one in await preview_runs(x.api, x.acme)] == [mine]
        assert await x.expire_runs() == (1, 0)
        assert await x.runs() == {theirs}

    with_past(tenants, migrated, scenario)


def test_the_cap_and_the_clock_check(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        old = [await x.run(500 - n) for n in range(4)]  # the oldest first
        now = datetime.now(UTC)
        for clock in (now + timedelta(days=2), now - timedelta(days=2)):
            with pytest.raises(DBAPIError, match="clocks"):
                await x.expire_runs(clock=clock)
        for most in (0, 501):
            with pytest.raises(DBAPIError, match="between 1 and 500"):
                await x.expire_runs(most)
        assert await x.runs() == set(old)

        assert await x.expire_runs(1) == (1, 3)
        assert await x.runs() == set(old[1:])
        # 499 of the week's 500 are used: a repeated call does not start again from zero.
        await x.admin.execute(
            "INSERT INTO forecasting.expired_runs (tenant_id, run_id) SELECT $1, gen_random_uuid() "
            "FROM generate_series(1, 498)",
            x.acme.tenant_id,
        )
        assert await x.expire_runs() == (1, 2)
        assert await x.expire_runs() == (0, 2)
        await x.admin.execute("UPDATE forecasting.expired_runs SET expired_at = expired_at - interval '6 days'")
        assert await x.expire_runs() == (2, 0)

    with_past(tenants, migrated, scenario)


def test_the_worker_cannot_delete_directly(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.run(500)
        for statement in (
            "DELETE FROM forecasting.runs",
            "DELETE FROM forecasting.run_pins",
            "DELETE FROM planning.plan_versions",
            "DELETE FROM forecasting.expired_runs",
            "INSERT INTO forecasting.expired_runs (tenant_id, run_id) VALUES (gen_random_uuid(), gen_random_uuid())",
        ):
            with pytest.raises(DBAPIError, match="permission denied"):
                async with x.work.transaction(x.acme) as connection:
                    await connection.execute(text(statement))
        for call in ("forecasting.expire_runs(1, now())", "planning.expire_frozen_plans(1, now())"):
            with pytest.raises(DBAPIError, match="permission denied"):  # nor the API at all
                async with x.api.transaction(x.acme) as connection:
                    await connection.execute(text(f"SELECT * FROM {call}"))  # noqa: S608
        assert await x.expire_runs() == (1, 0)
        with pytest.raises(DBAPIError, match="closed_at"):  # a record is not closed before 7 days
            async with x.work.transaction(x.acme) as connection:
                await connection.execute(text("UPDATE forecasting.expired_runs SET closed_at = now()"))

    with_past(tenants, migrated, scenario)


def test_publishing_or_pinning_meanwhile_never_leaves_half_a_run(migrated: str, tenants: list[TenantContext]) -> None:
    """Whoever is first wins: the pass waits for a transaction that has the run, then leaves it."""

    async def scenario(x: Past) -> None:
        pinned, shown = await x.run(500), await x.run(500)
        await x.publish(pinned)
        async with x.api.transaction(x.acme) as connection:
            await pin_published_run_in(connection, x.acme, pinned)
            await x.publish(await x.run(1))
            passing = asyncio.create_task(x.expire_runs())
            await asyncio.sleep(0.5)
            assert not passing.done()
        assert await passing == (1, 0)
        assert pinned in await x.runs() and shown not in await x.runs()

        late = await x.run(500)
        async with x.work.transaction(x.acme) as connection:
            await connection.execute(
                text("INSERT INTO forecasting.published_runs (tenant_id, scope, run_id) VALUES (:t, 'other', :r)"),
                {"t": x.acme.tenant_id, "r": late},
            )
            passing = asyncio.create_task(x.expire_runs())
            await asyncio.sleep(0.5)
            assert not passing.done()
        assert await passing == (0, 0)
        assert late in await x.runs()

    with_past(tenants, migrated, scenario)


def test_the_longest_life_of_a_run_is_the_one_the_database_counts_from() -> None:
    assert timedelta(minutes=760) == RUN_LIFETIME  # migration c5a8e1f4d729


@pytest.mark.whole
def test_a_new_reference_to_a_run_or_a_plan_must_be_known_to_retention(migrated: str, connect: Connect) -> None:
    """The functions of migration c5a8e1f4d729 delete, or keep a run or plan for, every table that names one. A table
    or column that starts to must be added to them, then here."""

    async def scenario() -> None:
        owner = await connect(OWNER, migrated)
        try:
            columns = await owner.fetch(
                "SELECT c.table_schema || '.' || c.table_name || '.' || c.column_name AS c "
                "FROM information_schema.columns c "
                "WHERE c.table_name !~ '^events_[0-9]' "  # the audit log's months
                "AND c.table_schema NOT IN ('pg_catalog', 'information_schema') "
                "AND c.column_name ~ '(^|_)(run_id|plan_version_id|based_on|target_id)$'"
            )
            references = await owner.fetch(
                "SELECT DISTINCT conrelid::regclass::text || ' > ' || confrelid::regclass::text AS t "
                "FROM pg_constraint WHERE contype = 'f' AND confrelid = ANY (ARRAY['forecasting.runs', "
                "'forecasting.run_pins', 'planning.plan_versions', 'planning.adjustments', 'forecasting.exports'"
                "]::regclass[])"
            )
        finally:
            await owner.close()
        assert {row["c"] for row in columns} == {
            "audit.events.target_id",  # kept: ids only
            "forecasting.expired_runs.run_id",
            "forecasting.exports.plan_version_id",
            "forecasting.exports.run_id",
            "forecasting.pruned_projections.run_id",
            "forecasting.published_runs.run_id",
            "forecasting.run_accuracy.run_id",
            "forecasting.run_pins.run_id",
            "forecasting.run_projections.run_id",
            "forecasting.run_starts.run_id",  # deleted after two days, at the tenant's next start
            "inventory.policy_simulations.run_id",  # kept: ids only, and its results stay
            "inventory.replenishment_calculations.plan_version_id",  # kept: ids only
            "inventory.replenishment_calculations.run_id",  # as above
            "notifications.notices.plan_version_id",  # deleted after 90 days
            "notifications.notices.run_id",  # as above
            "planning.adjustment_folds.plan_version_id",
            "planning.adjustments.plan_version_id",
            "planning.comments.plan_version_id",  # goes with the plan
            "planning.demand_review_owners.plan_version_id",  # as above
            "planning.demand_review_sign_offs.plan_version_id",  # as above
            "planning.demand_reviews.plan_version_id",  # as above
            "planning.expired_plans.plan_version_id",
            "planning.fva_results.plan_version_id",  # goes with the plan's row of plan_accuracy
            "planning.grid_load_failures.plan_version_id",
            "planning.grid_loads.target_id",
            "planning.plan_accuracy.plan_version_id",  # goes with the plan
            "planning.plan_version_hierarchies.plan_version_id",
            "planning.plan_versions.based_on",
            "planning.plan_versions.run_id",
            "platform.grant_runs.first_run_id",  # a workflow's
            "sop.cycles.plan_version_id",  # emptied with the plan
            "sop.stage_moves.plan_version_id",  # kept: ids only
            "suppliers.copies.plan_version_id",  # kept: ids only, and its numbers are its own
            "support.plan_numbers.run_id",  # a view: it keeps nothing
            "support.plan_versions.based_on",  # a view: it keeps nothing
            "support.plan_versions.run_id",
        }
        assert {row["t"] for row in references} == {
            "forecasting.exports > forecasting.runs",
            "forecasting.exports > planning.plan_versions",
            "forecasting.pruned_projections > forecasting.runs",
            "forecasting.published_runs > forecasting.runs",
            "forecasting.run_accuracy > forecasting.runs",
            "forecasting.run_pins > forecasting.runs",
            "forecasting.run_projections > forecasting.runs",
            "planning.adjustment_folds > planning.adjustments",
            "planning.adjustments > planning.adjustments",
            "planning.adjustments > planning.plan_versions",
            "planning.comments > planning.adjustments",
            "planning.comments > planning.plan_versions",
            "planning.demand_reviews > planning.plan_versions",
            "planning.grid_load_failures > planning.plan_versions",
            "planning.plan_accuracy > planning.plan_versions",
            "planning.plan_version_hierarchies > planning.plan_versions",
            "planning.plan_versions > forecasting.run_pins",
            "planning.plan_versions > planning.plan_versions",
            "sop.cycles > planning.plan_versions",
        }

    asyncio.run(scenario())


@pytest.mark.whole
def test_a_new_clickhouse_table_of_a_run_or_a_plan_must_be_emptied_too(clickhouse_database: str) -> None:
    async def scenario(s: Any) -> None:  # noqa: ANN401
        rows = await s.clickhouse.query(
            s.admin,
            "SELECT c.name AS key, c.table AS name FROM system.columns c JOIN system.tables t "
            "ON t.database = c.database AND t.name = c.table WHERE c.database = {db:String} "
            "AND c.name IN ('run_id', 'plan_version_id') AND t.engine LIKE '%MergeTree'",  # those that hold rows
            {"db": s.clickhouse.database},
        )
        found = {(str(row["key"]), str(row["name"])) for row in rows}
        emptied = {("run_id", name) for name in run_retention.TABLES}
        assert found == emptied | {("plan_version_id", name) for name in plan_retention.TABLES}

    run_with_serving(scenario)
