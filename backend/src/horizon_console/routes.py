"""The console's routes, `/console/v1` (09-api-design §2): the tenants, and each one's plan and limits.

They show who a tenant is, its plan and how much it uses, as counts. No route reads what a tenant has: the database
role could not (`console_rt`).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.billing import api as billing
from horizon.modules.tenancy import api as tenancy
from horizon_console.identity import Caller, Tenant, platform_admin

router = APIRouter(prefix="/console/v1", dependencies=[Depends(platform_admin)])

MAX_LIMIT = 2_147_483_647  # the column's integer


def _unit_of_work(request: Request) -> UnitOfWork:
    unit_of_work = request.app.state.unit_of_work
    if not isinstance(unit_of_work, UnitOfWork):
        raise RuntimeError("the console runs with a database: set HORIZON_PG_*")
    return unit_of_work


Database = Annotated[UnitOfWork, Depends(_unit_of_work)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TenantOut(_Model):
    id: UUID
    slug: str
    name: str
    status: tenancy.TenantStatus
    created_at: datetime

    @classmethod
    def of(cls, tenant: tenancy.Tenant) -> TenantOut:
        return cls(id=tenant.id, slug=tenant.slug, name=tenant.name, status=tenant.status, created_at=tenant.created_at)


class PlanIn(_Model):
    plan: str = Field(max_length=40, description="essencial, profissional or enterprise")
    active_series_limit: int | None = Field(ge=1, le=MAX_LIMIT, description="Negotiated; null: the plan's")
    planner_seats_limit: int | None = Field(ge=1, le=MAX_LIMIT, description="With extra seats sold; null: the plan's")


class PlanOut(_Model):
    plan: str
    since: datetime
    active_series_limit: int | None = Field(description="The tenant's own limit; null: the plan's")
    planner_seats_limit: int | None = Field(description="The tenant's own limit; null: the plan's")
    frozen_plan_years: int | None = Field(description="From the contract; changed by the command `set-plan` only")

    @classmethod
    def of(cls, one: billing.Subscription) -> PlanOut:
        return cls(
            plan=one.plan,
            since=one.since,
            active_series_limit=one.active_series_limit,
            planner_seats_limit=one.planner_seats_limit,
            frozen_plan_years=one.frozen_plan_years,
        )


class MeterOut(_Model):
    meter: billing.Meter
    peak: int | None = Field(description="This month's largest daily count; null before the first")
    limit: int | None = Field(description="What the peak is compared with; null without a plan or a limit")
    state: billing.LimitState


class TenantDetailOut(TenantOut):
    plan: PlanOut | None
    month: str = Field(description="YYYY-MM, in UTC: the month of `usage`")
    usage: list[MeterOut]


Prefix = Annotated[
    str, Query(pattern=r"^[a-z][a-z0-9-]{0,39}$", description="Only tenants whose slug starts with this")
]


@router.get("/tenants")
@raises()
async def list_tenants(
    database: Database, page: Annotated[PageParams, Depends(page_params)], slug: Prefix | None = None
) -> CursorPage[TenantOut]:
    """All tenants, by slug."""
    found, cursor = await tenancy.list_tenants(database, page, prefix=slug or "")
    return CursorPage(items=[TenantOut.of(tenant) for tenant in found], next_cursor=cursor)


@router.get("/tenants/{tenant_id}")
@raises(tenancy.TenantNotFound)
async def read_tenant(context: Tenant, database: Database, response: Response) -> TenantDetailOut:
    """A tenant, its plan and this month's usage. The `ETag` is the plan's version, for a change of it."""
    tenant = await tenancy.get_tenant(database, context)
    report = await billing.usage_report(database, context, datetime.now(UTC).date())
    response.headers["ETag"] = quoted(billing.version_of(report.subscription))
    return TenantDetailOut(
        **TenantOut.of(tenant).model_dump(),
        plan=None if report.subscription is None else PlanOut.of(report.subscription),
        month=report.month.strftime("%Y-%m"),
        usage=[MeterOut(meter=one.meter, peak=one.peak, limit=one.limit, state=one.state) for one in report.meters],
    )


@router.put("/tenants/{tenant_id}/plan")
@audited("subscription.changed")
@raises(tenancy.TenantNotFound, tenancy.TenantErased, billing.InvalidPlan)
async def change_plan(
    body: PlanIn, context: Tenant, actor: Caller, database: Database, version: IfMatch, response: Response
) -> PlanOut:
    """Put the tenant on a plan, with limits of its own or the plan's. The tenant's log records it, with what it
    replaced."""
    await _refuse_missing_or_erased(database, context)
    subscription = await billing.change_plan(
        database,
        context,
        body.plan,
        active_series_limit=body.active_series_limit,
        planner_seats_limit=body.planner_seats_limit,
        check_version=lambda current: version.check(billing.version_of(current)),
        actor=actor,
    )
    response.headers["ETag"] = quoted(billing.version_of(subscription))
    return PlanOut.of(subscription)


async def _refuse_missing_or_erased(database: UnitOfWork, context: TenantContext) -> None:
    await tenancy.get_tenant(database, context)
    await tenancy.refuse_erased(database, context)
