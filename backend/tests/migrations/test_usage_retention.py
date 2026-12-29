"""Retention of usage records and warnings (issue #464): a tenant's month goes 5 years after it ended, through one
function, and nothing else can delete them. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.exc import DBAPIError
from temporalio.client import WorkflowFailureError
from temporalio.worker import Worker
from test_audit_retention import month  # month(0): the last one due; month(-1): the first one kept
from test_ingestion import ACTOR, grants, new_tenant, runtime

from horizon.core.db_roles import ADMIN, API, OWNER, RUNTIME_ROLES, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.billing.application.usage import expire_usage
from horizon.modules.tenancy.application.retention_hold import hold_retention, release_retention

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
ONE_DAY = timedelta(days=1)
LAST_DUE = month(-1) - ONE_DAY  # the last day of the last month that is due


async def record(tenant: TenantContext, *days: date, warned: bool = True) -> None:
    """A count on each day, and its month's two warnings."""
    async with runtime(API) as (work, _):
        now = datetime.now(UTC)
        await billing.set_plan(work, tenant, "enterprise", active_series_limit=10, actor=ACTOR, now=now)
    async with runtime(WORKER) as (work, _):
        for day in days:
            await billing.record_daily_usage(
                work, tenant, billing.Meter.ACTIVE_SERIES, day, 12 if warned else 1, actor=ACTOR
            )


async def expire(tenant: TenantContext) -> tuple[int, int, int]:
    """How many days, warnings and invoices went."""
    async with runtime(WORKER) as (work, _):
        return await expire_usage(work, tenant, clock=datetime.now(UTC), actor=ACTOR)


async def left(connect: Connect, database: str, tenant: TenantContext) -> tuple[list[date], list[date]]:
    """The days and the months of warnings the tenant still has."""
    connection = await connect(ADMIN, database)
    try:
        days = "SELECT day FROM billing.usage_daily WHERE tenant_id = $1 ORDER BY day"
        months = "SELECT DISTINCT month FROM billing.usage_warnings WHERE tenant_id = $1 ORDER BY month"
        return (
            [row[0] for row in await connection.fetch(days, tenant.tenant_id)],
            [row[0] for row in await connection.fetch(months, tenant.tenant_id)],
        )
    finally:
        await connection.close()


def test_a_month_of_usage_goes_with_its_warnings(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await record(acme, month(0), LAST_DUE, month(-1), date.today())
        async with runtime(WORKER) as (work, _):  # the other meters go with it; 40 seats are past the plan's 30
            for meter in (billing.Meter.PLANNER_SEATS, billing.Meter.STORAGE_BYTES):
                await billing.record_daily_usage(work, acme, meter, month(0), 40, actor=ACTOR)

        assert await expire(acme) == (4, 4, 0)

        kept = [month(-1), date.today()]
        assert await left(connect, migrated, acme) == (kept, [day.replace(day=1) for day in kept])
        assert await expire(acme) == (0, 0, 0)
        async with runtime(API) as (work, _):
            wanted = audit.EventFilter(action="usage.expired")
            events, _ = await audit.list_events(work, acme, wanted, PageParams(10, None))
        assert [event.details for event in events] == [{"days": 4, "warnings": 4, "invoices": 0}]  # once

    asyncio.run(scenario())


def test_a_younger_month_and_another_tenant_stay(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await record(acme, month(-1))
        await record(globex, month(0))
        assert await expire(acme) == (0, 0, 0)
        assert await left(connect, migrated, globex) == ([month(0)], [month(0)])

    asyncio.run(scenario())


def test_twelve_months_at_a_time_the_oldest_first(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        months = [month(ago) for ago in range(13, -1, -1)]
        await record(acme, *months, warned=False)
        assert await expire(acme) == (12, 0, 0)
        assert (await left(connect, migrated, acme))[0] == months[12:]
        assert await expire(acme) == (2, 0, 0)

    asyncio.run(scenario())


def test_a_hold_keeps_the_tenants_usage(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        for tenant in (acme, globex):
            await record(tenant, month(0))
        async with runtime(API) as (work, _):
            await hold_retention(work, acme, "case-1", actor=ACTOR)
            assert (await expire(acme), await expire(globex)) == ((0, 0, 0), (1, 2, 0))
            owner = await connect(OWNER, migrated)
            try:  # nor does the owner
                await owner.execute("SELECT set_config('app.tenant_id', $1, false)", str(acme.tenant_id))
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                    await owner.execute("DELETE FROM billing.usage_daily")
            finally:
                await owner.close()
            await release_retention(work, acme, actor=ACTOR)
        assert await expire(acme) == (1, 2, 0)

    asyncio.run(scenario())


def test_a_hold_made_meanwhile(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await record(acme, month(0))
        api = await connect(API, migrated)
        try:
            holding = api.transaction()
            await holding.start()
            await api.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
            sql = "INSERT INTO tenancy.retention_holds (tenant_id, reference) VALUES ($1, 'case-1')"
            await api.execute(sql, acme.tenant_id)
            passing = asyncio.create_task(expire(acme))
            await asyncio.sleep(0.5)
            assert not passing.done()  # it waits for the hold, and then sees it
            await holding.commit()
            assert await asyncio.wait_for(passing, 5) == (0, 0, 0)
        finally:
            await api.close()

    asyncio.run(scenario())


def test_not_even_the_owner_deletes_younger_usage(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await record(acme, month(0), month(-1))
        for role in (OWNER, ADMIN):  # the administrator is a superuser: only the trigger stops it
            connection = await connect(role, migrated)
            try:
                await connection.execute("SELECT set_config('app.tenant_id', $1, false)", str(acme.tenant_id))
                for table, column in (("usage_daily", "day"), ("usage_warnings", "month")):
                    for statement in (
                        f"DELETE FROM billing.{table} WHERE {column} >= $1",  # noqa: S608
                        f"UPDATE billing.{table} SET quantity = 1 WHERE {column} < $1",  # noqa: S608
                    ):
                        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                            await connection.execute(statement, month(-1))
                    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                        await connection.execute(f"TRUNCATE billing.{table}")
                if role == ADMIN:  # a hold of a tenant that is not bound might not be seen
                    await connection.execute("SELECT set_config('app.tenant_id', '', false)")
                    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                        await connection.execute("DELETE FROM billing.usage_daily WHERE day < $1", month(-1))
            finally:
                await connection.close()

    asyncio.run(scenario())


def test_no_runtime_role_may_delete(migrated: str, connect: Connect) -> None:
    """Of the log and of usage: only the two functions may, each for one role and with a tenant bound."""

    async def scenario() -> None:
        owner = await connect(OWNER, migrated)
        try:
            holders = await owner.fetch(
                "SELECT r, t FROM unnest($1::text[]) r, unnest(ARRAY['audit.events', 'audit.dropped_months', "
                "'audit.month_holds', 'billing.usage_daily', 'billing.usage_warnings']) t "
                "WHERE has_table_privilege(r, t, 'DELETE') OR has_table_privilege(r, t, 'TRUNCATE')",
                list(RUNTIME_ROLES),
            )
        finally:
            await owner.close()
        assert holders == []
        for role in RUNTIME_ROLES:
            connection = await connect(role, migrated)
            try:
                with pytest.raises(asyncpg.InsufficientPrivilegeError) as refused:
                    await connection.execute("SELECT * FROM billing.expire_usage(now())")
                assert ("no tenant is bound" in str(refused.value)) == (role == WORKER), role
            finally:
                await connection.close()

    asyncio.run(scenario())


def test_the_clocks_must_agree(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await record(acme, month(0))
        async with runtime(WORKER) as (work, _):
            for days in (-2, 2):
                with pytest.raises(DBAPIError, match="clocks of the caller and the database differ"):
                    await expire_usage(work, acme, clock=datetime.now(UTC) + days * ONE_DAY, actor=ACTOR)
        assert (await left(connect, migrated, acme))[0] == [month(0)]

    asyncio.run(scenario())


def test_the_daily_job_deletes_also_when_the_count_failed(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await record(acme, month(0))
        client, issuer = await connect_temporal(load_settings()), grants()
        async with runtime(API) as (api, _), runtime(WORKER) as (work, _):
            async with Worker(
                client,
                task_queue=billing.BILLING_TASK_QUEUE,
                workflows=billing.WORKFLOWS,
                activities=billing.worker_activities(work, None),  # no ClickHouse: the count fails
                interceptors=[TenantGrantInterceptor(issuer, GrantRuns.in_postgres(work))],
            ):
                day = date(2026, 12, 16)
                await billing.start_daily_usage(client, issuer, StartedRuns.in_postgres(api), acme, day)
                handle = client.get_workflow_handle(
                    workflow_id(str(acme.tenant_id), billing.DAILY_KIND, day.isoformat())
                )
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(handle.result(), 60)
        assert await left(connect, migrated, acme) == ([day], [])  # the seats of the day, the only count that worked

    asyncio.run(scenario())
