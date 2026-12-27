"""Usage metering (issue #113) on a migrated throwaway database, a throwaway ClickHouse database and the local
stack: the active series definition, append-only daily records, warnings before blocks, the daily job through the
scheduler, and the usage route. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from temporalio.worker import Worker
from test_backtest_runs import history
from test_demand_snapshots import committed
from test_ingestion import grants, new_tenant, runtime
from test_upload_routes import VIEWER, Api, HeaderIdentity

from horizon.core.clickhouse import ClickHouse, TenantIdentities, admin_credentials, provision_tenant
from horizon.core.db_roles import ADMIN, API, OWNER, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.permissions import TENANT_ADMIN
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints import admin
from horizon.entrypoints.api import create_app
from horizon.entrypoints.scheduler import starters
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.forecasting.application.usage import active_series
from horizon.modules.forecasting.infrastructure import runs_table

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ACTOR = audit.Actor.system("t-test:daily-usage:test")
DAY = date(2026, 12, 16)  # a Wednesday: its week (the history's bucket) starts on 2026-12-14
ADMINS = (TENANT_ADMIN,)
Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]  # the `connect` fixture


async def publish(work: UnitOfWork, context: TenantContext, scope: str, snapshot_id: uuid.UUID) -> uuid.UUID:
    """A completed run of `scope`, published: what the count reads in PostgreSQL. Its rows go to ClickHouse below."""
    run_id = uuid.uuid4()
    values = {
        "scope": scope,
        "snapshot_id": snapshot_id,
        "as_of": DAY,
        "horizon": 4,
        "configuration": {},
        "configuration_sha256": "0" * 64,
        "code_version": "test",
        "status": "completed",
        "output_manifest_sha256": "2" * 64,
        "finished_at": datetime.now(UTC) + timedelta(hours=1),  # after the database's now(), whatever its clock
    }
    async with work.transaction(context) as connection:
        await runs_table.insert_run(connection, context.tenant_id, run_id, values)
        await runs_table.claim_pointer(connection, context.tenant_id, scope, run_id)
    return run_id


async def unpublished(work: UnitOfWork, context: TenantContext, snapshot_id: uuid.UUID) -> uuid.UUID:
    run_id = uuid.uuid4()
    values = {
        "scope": "draft",
        "snapshot_id": snapshot_id,
        "as_of": DAY,
        "horizon": 4,
        "configuration": {},
        "configuration_sha256": "1" * 64,
        "code_version": "test",
        "status": "completed",
        "output_manifest_sha256": "2" * 64,
        "finished_at": datetime.now(UTC) + timedelta(hours=1),  # after the database's now(), whatever its clock
    }
    async with work.transaction(context) as connection:
        await runs_table.insert_run(connection, context.tenant_id, run_id, values)
    return run_id


HISTORY = (
    "INSERT INTO demand_history (tenant_id, source, series_id, item_code, location_code, customer_code, "
    "channel_code, demand_type, period_start, quantity, value, observation_state) VALUES "
    "({t:UUID}, {source:String}, {series:UInt64}, '', '', '', '', '', {period:Date}, {quantity:Nullable(Float64)}, "
    "NULL, 'observed')"
)
FORECAST = (
    "INSERT INTO forecast (tenant_id, run_id, run_date, source, series_id, item_code, location_code, customer_code, "
    "channel_code, demand_type, period_start, lag, model, forecast, quantile_levels, quantiles) VALUES "
    "({t:UUID}, {run:UUID}, today(), 's', {series:UInt64}, '', '', '', '', '', {period:Date}, 1, 'ets', 1, [], [])"
)


def test_active_series_follow_the_pricing_definition(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def main() -> None:
        settings = load_settings(local_database_role=ADMIN)
        clickhouse, identities, root = (
            ClickHouse.from_settings(settings),
            TenantIdentities.from_settings(settings),
            admin_credentials(settings),
        )
        assert clickhouse is not None and identities is not None and root is not None
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        snapshot = await committed(acme, history())
        try:
            for tenant in (acme, globex):
                await provision_tenant(clickhouse, root, identities, tenant.tenant_id)
            async with runtime(WORKER) as (work, _):
                assert await active_series(work, clickhouse, identities, acme, DAY) == 0  # no forecast level yet
                default = await publish(work, acme, "default", snapshot.id)
                promo = await publish(work, acme, "promo", snapshot.id)
                draft = await unpublished(work, acme, snapshot.id)
            batch = await identities.batch(acme.tenant_id)
            await clickhouse.execute(
                batch,
                "INSERT INTO snapshot_files (tenant_id, snapshot_id, source) VALUES ({t:UUID}, {s:UUID}, 'f1')",
                {"t": acme.tenant_id, "s": snapshot.id},
            )
            for series, period, quantity in (
                (1, date(2026, 11, 30), 5.0),  # recent demand: active
                (2, date(2026, 11, 30), 0.0),  # zero demand: not demand
                (3, date(2024, 12, 9), 4.0),  # older than 24 months
                (4, date(2026, 11, 30), None),  # no quantity
                (9, date(2024, 12, 23), 2.0),  # inside the 24 months
                (10, date(2026, 12, 21), 3.0),  # after the day
            ):
                await clickhouse.execute(
                    batch,
                    HISTORY,
                    {"t": acme.tenant_id, "source": "f1", "series": series, "period": period, "quantity": quantity},
                )
            await clickhouse.execute(
                batch, HISTORY, {"t": acme.tenant_id, "source": "other", "series": 11, "period": DAY, "quantity": 1.0}
            )  # a file of no published run's snapshot
            for run, series, period in (
                (default, 5, date(2026, 12, 14)),  # the period that holds the day: open, no demand needed
                (default, 6, date(2026, 12, 7)),  # ended before the day
                (default, 1, date(2026, 12, 21)),  # also has demand: counted once
                (promo, 8, date(2026, 12, 28)),  # another scope's open forecast
                (promo, 5, date(2026, 12, 21)),  # shared by two scopes: counted once
                (draft, 7, date(2026, 12, 21)),  # not published
            ):
                await clickhouse.execute(
                    batch, FORECAST, {"t": acme.tenant_id, "run": run, "series": series, "period": period}
                )
            async with runtime(WORKER) as (work, _):
                assert await active_series(work, clickhouse, identities, acme, DAY) == 4  # series 1, 5, 8 and 9
                assert await active_series(work, clickhouse, identities, globex, DAY) == 0
        finally:
            await clickhouse.aclose()

    asyncio.run(main())


async def _refused(connection: asyncpg.Connection, statement: str, tenant: uuid.UUID) -> bool:
    try:
        async with connection.transaction():
            await connection.execute(f"SET LOCAL app.tenant_id = '{tenant}'")
            await connection.execute(statement)
    except asyncpg.InsufficientPrivilegeError:
        return True
    return False


def test_usage_records_are_append_only_even_for_the_owner(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(WORKER) as (work, _):
            first = await billing.record_daily_usage(work, acme, billing.Meter.ACTIVE_SERIES, DAY, 120, actor=ACTOR)
            again = await billing.record_daily_usage(work, acme, billing.Meter.ACTIVE_SERIES, DAY, 999, actor=ACTOR)
        assert (first.quantity, again.quantity) == (120, 120)  # the first write of the day wins
        changes = (
            "UPDATE billing.usage_daily SET quantity = 1",
            "DELETE FROM billing.usage_daily",
            "TRUNCATE billing.usage_daily",
            "TRUNCATE billing.usage_warnings",
        )
        for role in (WORKER, API, OWNER):
            connection = await connect(role, migrated)
            try:
                refused = [await _refused(connection, change, acme.tenant_id) for change in changes]
            finally:
                await connection.close()
            assert refused == [True] * len(changes), role
        async with runtime(API) as (api_work, _):
            report = await billing.usage_report(api_work, acme, DAY)
        assert [list(meter.days) for meter in report.meters] == [[(DAY, 120)], [], []]

    asyncio.run(main())


def test_limits_warn_once_at_80_and_100_percent_and_never_block_active_series(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def two_tenants() -> tuple[TenantContext, TenantContext]:
        return await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")

    acme, globex = asyncio.run(two_tenants())
    assert admin.main(["set-plan", "--tenant", str(acme.tenant_id), "--plan", "enterprise",
                           "--active-series-limit", "10"]) == 0  # fmt: skip

    async def main() -> None:
        counts = [(1, 7), (2, 8), (3, 9), (4, 12), (5, 11)]
        async with runtime(WORKER) as (work, _):
            raised = [
                (
                    await billing.record_daily_usage(
                        work, acme, billing.Meter.ACTIVE_SERIES, DAY.replace(day=day), count, actor=ACTOR
                    )
                ).raised  # fmt: skip
                for day, count in counts
            ]
            next_month = await billing.record_daily_usage(
                work, acme, billing.Meter.ACTIVE_SERIES, date(2027, 1, 1), 12, actor=ACTOR
            )
            await billing.record_daily_usage(work, globex, billing.Meter.ACTIVE_SERIES, DAY, 10_000, actor=ACTOR)
        async with runtime(API) as (api_work, _):
            report = await billing.usage_report(api_work, acme, DAY)
            other = await billing.usage_report(api_work, globex, DAY)
            events, _ = await audit.list_events(
                api_work, acme, audit.EventFilter(action="usage.limit_warning"), PageParams(10, None)
            )

        assert raised == [(), (80,), (), (100,), ()]
        assert next_month.raised == (80, 100)  # a new month warns again
        meter = report.meters[0]
        assert (meter.peak, meter.limit, meter.state) == (12, 10, billing.LimitState.LIMIT_REACHED)
        assert [(w.threshold, w.quantity) for w in meter.warnings] == [(80, 8), (100, 12)]
        assert report.subscription is not None and report.subscription.plan == "enterprise"
        async with runtime(API) as (api_work, _):
            operator = audit.Actor.operator("set-plan")
            now = datetime.now(UTC)
            same = await billing.set_plan(api_work, acme, "enterprise", active_series_limit=20, actor=operator, now=now)
            moved = await billing.set_plan(
                api_work, acme, "essencial", active_series_limit=None, actor=operator, now=now
            )
        assert (same.since, same.active_series_limit) == (report.subscription.since, 20)  # a new limit, same plan
        assert moved.since > same.since and moved.limit(billing.Meter.ACTIVE_SERIES) == 5_000
        assert [event.actor_id for event in events] == [ACTOR.id] * 4  # December 80 and 100, January both
        unplanned = other.meters[0]  # no plan: recorded, nothing to compare, no warning
        assert (unplanned.peak, unplanned.limit, unplanned.state, list(unplanned.warnings)) == (
            10_000,
            None,
            billing.LimitState.OK,
            [],
        )

    asyncio.run(main())


def test_seats_warn_once_and_never_block_and_storage_has_no_limit(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    plan = ["set-plan", "--tenant", str(acme.tenant_id), "--plan", "essencial"]
    seats, storage = billing.Meter.PLANNER_SEATS, billing.Meter.STORAGE_BYTES

    async def on(day: int, meter: billing.Meter, count: int) -> tuple[int, ...]:
        async with runtime(WORKER) as (work, _):
            recorded = await billing.record_daily_usage(work, acme, meter, DAY.replace(day=day), count, actor=ACTOR)
        return recorded.raised

    async def standing(meter: billing.Meter) -> tuple[int | None, int | None, billing.LimitState]:
        async with runtime(API) as (work, _):
            report = await billing.usage_report(work, acme, DAY)
        (found,) = [each for each in report.meters if each.meter is meter]
        return found.peak, found.limit, found.state

    assert admin.main([*plan, "--planner-seats-limit", "5"]) == 0  # three of the plan and two more
    assert [asyncio.run(on(day, seats, count)) for day, count in ((1, 3), (2, 4), (3, 4), (4, 5), (5, 9))] == [
        (),
        (80,),
        (),
        (100,),
        (),
    ]
    assert asyncio.run(standing(seats)) == (9, 5, billing.LimitState.LIMIT_REACHED)
    assert admin.main(plan) == 0  # left out, the limit is the plan's again
    assert asyncio.run(standing(seats)) == (9, 3, billing.LimitState.LIMIT_REACHED)
    assert admin.main([*plan, "--planner-seats-limit", "0"]) == 1

    assert asyncio.run(on(1, storage, 10**15)) == ()
    assert asyncio.run(standing(storage)) == (10**15, None, billing.LimitState.OK)


def test_the_scheduler_runs_the_daily_job_for_the_day_that_ended(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    assert admin.main(["billing-enroll", "--tenant", str(acme.tenant_id)]) == 0

    async def main() -> None:
        now = datetime(2026, 12, 17, 2, tzinfo=UTC)
        counted: list[tuple[uuid.UUID, date]] = []

        async def count(context: TenantContext, day: date) -> int:
            counted.append((context.tenant_id, day))
            return 42

        client = await connect_temporal(load_settings())
        issuer = grants()
        async with runtime(API) as (api_work, _), runtime(WORKER) as (work, _):
            async with api_work.engine.begin() as connection:  # the enrolment's due time, moved to this test's day
                await connection.execute(
                    text("UPDATE core.due_work SET due_at = :due WHERE tenant_id = :t AND kind = :kind"),
                    {"due": datetime(2026, 12, 17, 3, tzinfo=UTC), "t": acme.tenant_id, "kind": billing.DAILY_KIND},
                )
            async with Worker(
                client,
                task_queue=billing.BILLING_TASK_QUEUE,
                workflows=billing.WORKFLOWS,
                activities=billing.worker_activities(work, count),
                interceptors=[TenantGrantInterceptor(issuer, GrantRuns.in_postgres(work))],
            ):
                early = await run_due(api_work.engine, starters(api_work, client, issuer), now=now)
                tick = await run_due(api_work.engine, starters(api_work, client, issuer), now=now + timedelta(hours=1))
                for _ in range(100):
                    report = await billing.usage_report(api_work, acme, DAY)
                    if report.meters[0].days:
                        break
                    await asyncio.sleep(0.1)
            async with api_work.engine.connect() as connection:
                due = (
                    await connection.execute(
                        text("SELECT due_at FROM core.due_work WHERE tenant_id = :t AND kind = :kind"),
                        {"t": acme.tenant_id, "kind": billing.DAILY_KIND},
                    )
                ).scalar_one()

        assert (early.started, tick.started) == (0, 1)
        assert counted == [(acme.tenant_id, date(2026, 12, 16))]
        assert list(report.meters[0].days) == [(date(2026, 12, 16), 42)]
        assert due == datetime(2026, 12, 18, 3, tzinfo=UTC)

    asyncio.run(main())


def with_api(tenants: list[TenantContext], scenario: Callable[[Api, TenantContext], Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            await scenario(Api(http, app), acme)

    asyncio.run(main())


def test_only_tenant_admins_read_usage_and_only_their_own(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext) -> None:
        globex = await new_tenant(tenants, "globex")
        async with runtime(WORKER) as (work, _):
            await billing.record_daily_usage(work, acme, billing.Meter.ACTIVE_SERIES, DAY, 7, actor=ACTOR)
        read = await api.http.get("/v1/usage", params={"month": "2026-12"}, headers=api.caller(acme, ADMINS))
        theirs = await api.http.get("/v1/usage", params={"month": "2026-12"}, headers=api.caller(globex, ADMINS))
        viewer = await api.http.get("/v1/usage", params={"month": "2026-12"}, headers=api.caller(acme, VIEWER))
        invalid = await api.http.get("/v1/usage", params={"month": "2026-13"}, headers=api.caller(acme, ADMINS))

        assert read.status_code == 200, read.text
        body: dict[str, Any] = read.json()
        assert body["month"] == "2026-12" and body["plan"] is None
        assert [meter["meter"] for meter in body["meters"]] == ["active_series", "planner_seats", "storage_bytes"]
        assert body["meters"][:1] == [
            {
                "meter": "active_series",
                "peak": 7,
                "limit": None,
                "state": "ok",
                "days": [{"day": "2026-12-16", "quantity": 7}],
                "warnings": [],
            }
        ]
        assert theirs.json()["meters"][0]["days"] == []
        assert viewer.status_code == 403
        assert invalid.status_code == 422

    with_api(tenants, scenario)
