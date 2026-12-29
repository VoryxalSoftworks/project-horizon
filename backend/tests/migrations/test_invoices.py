"""Monthly invoices (issue #572) on a migrated throwaway database: made once from the usage records, never changed, held
when a price is missing, and the last one of a customer who leaves. The rules of the amounts are in the module's own
tests. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from temporalio.worker import Worker
from test_audit_retention import month as months_ago  # month(0): the last one due; month(-1): the first one kept
from test_ingestion import ACTOR, grants, new_tenant, runtime
from test_tenant_closing import Directory
from test_upload_routes import Api, with_api

from horizon.core.db_roles import ADMIN, API, OFFBOARD, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints import admin
from horizon.entrypoints.scheduler import starters
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.billing.application import invoices as service
from horizon.modules.billing.application.usage import expire_usage
from horizon.modules.billing.infrastructure.invoice_tables import Invoice
from horizon.modules.tenancy import api as tenancy

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
MARCH = date(2026, 3, 1)
APRIL = date(2026, 4, 1)
NOON = 12
APRIL_JOB = datetime(2026, 4, 1, 9, tzinfo=UTC)  # when March is invoiced
MAY_JOB = datetime(2026, 5, 1, 9, tzinfo=UTC)
TERMS = billing.Terms(first_month=MARCH)


async def on_plan(connect: Connect, database: str, tenant: TenantContext, plan: str, since: datetime) -> None:
    """The history a tenant on `plan` since then has. Only the trigger writes it, at the time of the change."""
    connection = await connect(ADMIN, database)
    try:
        await connection.execute(
            "INSERT INTO billing.plan_changes (tenant_id, changed_at, plan) VALUES ($1, $2, $3)",
            tenant.tenant_id,
            since,
            plan,
        )
    finally:
        await connection.close()


async def customer(
    connect: Connect, database: str, tenants: list[TenantContext], slug: str = "acme", plan: str = "essencial"
) -> TenantContext:
    """A tenant on `plan` since January 2026."""
    tenant = await new_tenant(tenants, slug)
    await on_plan(connect, database, tenant, plan, datetime(2026, 1, 10, NOON, tzinfo=UTC))
    return tenant


async def agree(tenant: TenantContext, terms: billing.Terms = TERMS, now: datetime = APRIL_JOB) -> datetime:
    async with runtime(API) as (work, _):
        return await billing.set_terms(work, tenant, terms, actor=ACTOR, now=now)


async def count(tenant: TenantContext, days: dict[date, int]) -> None:
    async with runtime(WORKER) as (work, _):
        for day, quantity in days.items():
            await billing.record_daily_usage(work, tenant, billing.Meter.ACTIVE_SERIES, day, quantity, actor=ACTOR)


async def make(tenant: TenantContext, clock: datetime = APRIL_JOB) -> tuple[int, int]:
    """How many months were issued, and how many are held."""
    async with runtime(WORKER) as (work, _):
        made = await service.make_invoices(work, tenant, clock=clock, actor=ACTOR)
    return made.issued, made.held


async def invoices(tenant: TenantContext) -> list[Invoice]:
    """With their lines, the newest first."""
    async with runtime(API) as (work, _):
        found, _ = await service.list_invoices(work, tenant, PageParams(50, None))
        return [await service.get_invoice(work, tenant, each.id) for each in found]


async def recorded(tenant: TenantContext) -> list[tuple[str, Any]]:
    async with runtime(API) as (work, _):
        events, _ = await audit.list_events(work, tenant, audit.EventFilter(), PageParams(50, None))
    return [(each.action, each.details) for each in reversed(events) if each.action.startswith("invoice.")]


def test_a_month_is_invoiced_from_its_usage_records(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await customer(connect, migrated, tenants)
        await agree(acme)
        await count(acme, {date(2026, 2, 28): 90_000, date(2026, 3, 5): 5_100, date(2026, 3, 20): 6_001, APRIL: 9_000})

        assert await make(acme) == (1, 0)

        [march] = await invoices(acme)
        assert (march.month, march.status, march.review_reason) == (MARCH, "issued", None)
        assert (march.series_peak, march.series_limit) == (6_001, 5_000)  # March's peak, not that of a day around it
        assert [(line.kind, line.quantity, line.amount) for line in march.lines] == [
            ("plan_fee", 1, 490_000),
            ("extra_series", 2, 120_000),
        ]
        assert (march.total, march.issued_at, march.due_on) == (610_000, APRIL_JOB, date(2026, 4, 16))
        assert await recorded(acme) == [("invoice.issued", {"month": "2026-03", "reason": None})]

    asyncio.run(scenario())


def test_a_change_of_plan_is_kept_by_the_database(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, _):
            for plan, seats in (("essencial", None), ("essencial", None), ("essencial", 5), ("profissional", None)):
                now = datetime.now(UTC)
                await billing.set_plan(
                    work, acme, plan, active_series_limit=None, planner_seats_limit=seats, actor=ACTOR, now=now
                )
        connection = await connect(ADMIN, migrated)
        try:
            rows = await connection.fetch(
                "SELECT plan, planner_seats_limit FROM billing.plan_changes WHERE tenant_id = $1 ORDER BY changed_at",
                acme.tenant_id,
            )
        finally:
            await connection.close()
        assert [tuple(row) for row in rows] == [("essencial", None), ("essencial", 5), ("profissional", None)]

    asyncio.run(scenario())


def test_a_repeat_makes_no_second_invoice(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await customer(connect, migrated, tenants)
        await agree(acme)
        await count(acme, {MARCH: 10, APRIL: 10})

        both = await asyncio.gather(make(acme), make(acme))  # at once: the second waits, and finds March made
        assert [held for _, held in both] == [0, 0]
        [march] = await invoices(acme)
        assert await make(acme) == (0, 0)
        assert await invoices(acme) == [march]

        assert await make(acme, MAY_JOB) == (1, 0)
        assert [each.month for each in await invoices(acme)] == [APRIL, MARCH]
        assert [details["month"] for _, details in await recorded(acme)] == ["2026-03", "2026-04"]

    asyncio.run(scenario())


def test_an_issued_invoice_is_append_only(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await customer(connect, migrated, tenants)
        await agree(acme)
        await count(acme, {MARCH: 10})
        await make(acme)
        before = await invoices(acme)

        # The worker's role, which writes invoices, then the superuser: the triggers stop both.
        async with runtime(WORKER) as (work, _):
            for change in (
                "UPDATE billing.invoices SET total = 1",
                "DELETE FROM billing.invoices",
                "UPDATE billing.invoice_lines SET amount = 1",
                "INSERT INTO billing.invoice_lines SELECT tenant_id, invoice_id, 9::smallint, kind, plan, first_day, "
                "last_day, quantity, unit_price, amount FROM billing.invoice_lines",
            ):
                with pytest.raises(DBAPIError):
                    async with work.transaction(acme) as connection:
                        await connection.execute(text(change))
        superuser = await connect(ADMIN, migrated)
        try:
            for change in (
                "UPDATE billing.invoices SET total = 1",
                "DELETE FROM billing.invoices",
                "TRUNCATE billing.invoices CASCADE",
                "UPDATE billing.invoice_lines SET amount = 1",
                "DELETE FROM billing.invoice_lines",
                "UPDATE billing.plan_changes SET plan = 'enterprise'",
                "DELETE FROM billing.plan_changes",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await superuser.execute(change)
        finally:
            await superuser.close()
        # New prices are those of the months to come.
        await agree(acme, replace(TERMS, negotiated_plan="essencial", monthly_fee=1, extra_block=1))
        await make(acme)
        assert await invoices(acme) == before

    asyncio.run(scenario())


def test_an_invoice_goes_5_years_after_the_month_it_was_due_in(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first, second = months_ago(1), months_ago(0)  # the second was due in the first month that is kept
        await on_plan(connect, migrated, acme, "essencial", datetime(first.year - 1, 1, 1, tzinfo=UTC))
        await count(acme, {first: 10, second: 10})
        for each in (first, second):
            following = date(each.year + each.month // 12, each.month % 12 + 1, 1)
            await agree(acme, billing.Terms(first_month=each, last_month=each))
            clock = datetime(following.year, following.month, 1, 9, tzinfo=UTC)
            assert await make(acme, clock) == (1, 0)

        async with runtime(WORKER) as (work, _):
            assert await expire_usage(work, acme, clock=datetime.now(UTC), actor=ACTOR) == (2, 0, 1)
        assert [each.month for each in await invoices(acme)] == [second]

    asyncio.run(scenario())


def test_a_tenant_without_terms_is_never_invoiced(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await customer(connect, migrated, tenants)
        await count(acme, {MARCH: 10})
        assert await make(acme) == (0, 0)
        assert await invoices(acme) == []

        connection = await connect(ADMIN, migrated)
        try:
            due = "SELECT due_at FROM core.due_work WHERE tenant_id = $1 AND kind = 'monthly-invoice'"
            assert await connection.fetch(due, acme.tenant_id) == []
            await agree(acme, now=datetime(2026, 3, 10, tzinfo=UTC))
            assert [row[0] for row in await connection.fetch(due, acme.tenant_id)] == [APRIL_JOB]
        finally:
            await connection.close()

    asyncio.run(scenario())


def test_a_missing_price_holds_the_invoice(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await customer(connect, migrated, tenants, plan="enterprise")  # its price is agreed with each customer
        await agree(acme)
        await count(acme, {MARCH: 250_001})

        assert await make(acme) == (0, 1)
        assert await make(acme) == (0, 1)  # looked at again, and said once
        [held] = await invoices(acme)
        assert (held.status, held.review_reason) == ("needs_review", "plan_price_missing")
        assert (held.total, held.issued_at, held.due_on, list(held.lines)) == (None, None, None, [])

        agreed = replace(TERMS, negotiated_plan="enterprise", monthly_fee=3_500_000, extra_block=25_000)
        assert await agree(acme, agreed) == APRIL_JOB  # due at once
        assert await make(acme) == (1, 0)
        [issued] = await invoices(acme)
        assert (issued.id, issued.status, issued.total) == (held.id, "issued", 3_525_000)
        assert [(action, details["reason"]) for action, details in await recorded(acme)] == [
            ("invoice.held", "plan_price_missing"),
            ("invoice.issued", None),
        ]

    asyncio.run(scenario())


def test_another_tenant_sees_nothing(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def prepared() -> tuple[TenantContext, TenantContext, Invoice]:
        acme = await customer(connect, migrated, tenants)
        globex = await customer(connect, migrated, tenants, "globex")
        await agree(acme)
        await count(acme, {MARCH: 5_001})
        await make(acme)
        assert await make(globex) == (0, 0)  # acme's terms are not globex's
        [march] = await invoices(acme)
        return acme, globex, march

    acme, globex, march = asyncio.run(prepared())

    async def scenario(api: Api) -> None:
        async def get(tenant: TenantContext, path: str, role: str = "tenant-admin") -> Any:  # noqa: ANN401
            return await api.http.get(path, headers=api.caller(tenant, (role,)))

        one = f"/v1/invoices/{march.id}"
        [listed] = (await get(acme, "/v1/invoices")).json()["items"]
        shown = (await get(acme, one)).json()
        assert listed["total"] == shown["total"] == {"amount": "5500.00", "currency": "BRL"}
        assert (shown["month"], shown["due_on"], shown["active_series_peak"]) == ("2026-03", "2026-04-16", 5_001)
        assert [line["amount"]["amount"] for line in shown["lines"]] == ["4900.00", "600.00"]

        assert (await get(globex, "/v1/invoices")).json()["items"] == []
        refused = await get(globex, one)
        assert (refused.status_code, refused.json()["code"]) == (404, "invoice_not_found")
        assert (await get(acme, one, "planner")).status_code == 403

        async with runtime(WORKER) as (work, _), work.transaction(globex) as connection:
            for table in ("terms", "invoices", "invoice_lines"):
                query = text(f"SELECT count(*) FROM billing.{table}")  # noqa: S608 - the names above
                assert (await connection.execute(query)).scalar_one() == 0, table

    with_api(scenario)


def test_the_final_invoice_comes_before_the_closing(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        now = datetime.now(UTC)
        this_month = now.date().replace(day=1)
        acme = await customer(connect, migrated, tenants)
        await agree(acme, billing.Terms(first_month=this_month), now)
        await count(acme, {this_month: 10})
        assert await make(acme, now) == (0, 0)  # the month is not over

        client = await connect_temporal(load_settings())
        async with runtime(WORKER) as (work, _), runtime(OFFBOARD) as (offboard, _):
            async with Worker(
                client,
                task_queue=billing.BILLING_TASK_QUEUE,
                workflows=billing.WORKFLOWS,
                activities=billing.worker_activities(work, None),
                interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
            ):
                held, last = await admin._final_invoice(load_settings(), acme.tenant_id, this_month)
                assert last is not None
                assert (held, last.status, last.total) == (0, "issued", 490_000)  # the whole month

                # A price put right afterwards does not start the invoices again.
                await agree(acme, billing.Terms(first_month=this_month, extra_seat=9_000), now)

                directory = Directory(acme.tenant_id)
                await tenancy.close_tenant(
                    offboard, acme, slug="acme", reference="REQ-1", actor=ACTOR, directory=directory
                )
                with pytest.raises(billing.InvalidTerms, match="closed"):
                    await admin._final_invoice(load_settings(), acme.tenant_id, this_month)
        next_year = now.replace(year=now.year + 1, day=1)
        assert await make(acme, next_year) == (0, 0)  # nothing after the last month
        assert [each.month for each in await invoices(acme)] == [this_month]

        async with runtime(API) as (work, _):  # a customer who comes back
            back = billing.Terms(first_month=this_month)
            await billing.set_terms(work, acme, back, actor=ACTOR, now=now, clear_last_month=True)
        assert (await make(acme, next_year))[1] > 0  # held: nobody counted those months

    asyncio.run(scenario())


def test_a_month_that_the_terms_leave_out_meanwhile_is_not_made(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await customer(connect, migrated, tenants)
        await agree(acme, billing.Terms(first_month=MARCH, last_month=MARCH))
        await count(acme, {MARCH: 10, APRIL: 10})
        async with runtime(WORKER) as (work, _):  # a job that had read the terms before
            assert await service._invoice_month(work, acme, APRIL, clock=MAY_JOB, actor=ACTOR) is None
        assert await invoices(acme) == []

    asyncio.run(scenario())


def test_the_scheduler_starts_the_job_of_a_due_tenant(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await customer(connect, migrated, tenants)
        await count(acme, {MARCH: 10})
        await agree(acme, replace(TERMS, last_month=MARCH), datetime(2026, 3, 10, tzinfo=UTC))
        client, issuer = await connect_temporal(load_settings()), grants()
        async with runtime(API) as (api, _), runtime(WORKER) as (work, _):
            async with Worker(
                client,
                task_queue=billing.BILLING_TASK_QUEUE,
                workflows=billing.WORKFLOWS,
                activities=billing.worker_activities(work, None),
                interceptors=[TenantGrantInterceptor(issuer, GrantRuns.in_postgres(work))],
            ):
                await run_due(api.engine, starters(api, client, issuer), now=APRIL_JOB)
                for _ in range(100):
                    if found := await invoices(acme):
                        break
                    await asyncio.sleep(0.1)
        assert [(each.month, each.status) for each in found] == [(MARCH, "issued")]
        connection = await connect(ADMIN, migrated)
        try:
            due = "SELECT due_at FROM core.due_work WHERE tenant_id = $1 AND kind = 'monthly-invoice'"
            assert await connection.fetchval(due, acme.tenant_id) == MAY_JOB
        finally:
            await connection.close()

    asyncio.run(scenario())
