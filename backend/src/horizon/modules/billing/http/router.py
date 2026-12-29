"""HTTP routes of the billing module: the tenant's usage against its plan (issues #113 and #319)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.billing.application import usage as service
from horizon.modules.billing.domain.usage import LimitState, Meter

router = api_router(tags=["billing"], dependencies=[Depends(no_planning_data("how much of the plan is used"))])

Month = Annotated[
    str | None,
    Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="YYYY-MM, in UTC; the current month by default"),
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DayOut(_Model):
    day: date
    quantity: int = Field(description="Active series, planner seats, or bytes, by the meter")


class WarningOut(_Model):
    threshold: int = Field(description="Percent of the limit")
    quantity: int
    limit: int
    raised_at: datetime


class MeterOut(_Model):
    meter: Meter
    peak: int | None = Field(description="The month's largest daily record: what the plan's limit is compared with")
    limit: int | None = Field(
        description="The plan's limit, or the tenant's own; null without a plan, and for storage, which has none"
    )
    state: LimitState
    days: list[DayOut]
    warnings: list[WarningOut]


class UsageOut(_Model):
    month: str
    plan: str | None
    meters: list[MeterOut]


@router.get("/usage", dependencies=[Depends(require_permission(Permission.USAGE_READ))])
@raises()
async def read_usage(identity: Identity, database: Database, month: Month = None) -> UsageOut:
    """The month's usage per meter: each day's record, the peak, the plan's limit and where the peak stands.
    Records are counted once a day and never change; a day that could not be counted has none. Active series and
    planner seats warn at 80 % and 100 % and never block. Storage is the bytes in the lake and an estimate of those in
    ClickHouse, and has no limit."""
    first = date.fromisoformat(f"{month}-01") if month else datetime.now(UTC).date().replace(day=1)
    report = await service.usage_report(database, identity.tenant, first)
    return UsageOut(
        month=report.month.strftime("%Y-%m"),
        plan=None if report.subscription is None else report.subscription.plan,
        meters=[
            MeterOut(
                meter=one.meter,
                peak=one.peak,
                limit=one.limit,
                state=one.state,
                days=[DayOut(day=day, quantity=quantity) for day, quantity in one.days],
                warnings=[
                    WarningOut(threshold=w.threshold, quantity=w.quantity, limit=w.limit, raised_at=w.raised_at)
                    for w in one.warnings
                ],
            )
            for one in report.meters
        ],
    )
