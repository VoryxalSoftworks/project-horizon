"""HTTP routes of the billing module: the tenant's usage against its plan (issues #113 and #319), and its invoices
(issue #572)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.billing.application import invoices as billed
from horizon.modules.billing.application import usage as service
from horizon.modules.billing.domain.invoices import InvoiceNotFound, InvoiceStatus, Line, LineKind, ReviewReason
from horizon.modules.billing.domain.prices import reais
from horizon.modules.billing.domain.usage import LimitState, Meter
from horizon.modules.billing.infrastructure.invoice_tables import Invoice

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


class MoneyOut(_Model):
    amount: str = Field(description="A decimal string", examples=["4900.00"])
    currency: Literal["BRL"]

    @classmethod
    def of(cls, centavos: int) -> Self:
        return cls(amount=reais(centavos), currency="BRL")


class InvoiceOut(_Model):
    id: UUID
    month: str = Field(description="YYYY-MM, in UTC", examples=["2027-04"])
    status: InvoiceStatus = Field(description="An issued invoice never changes; one that needs review has no total yet")
    review_reason: ReviewReason | None
    plan: str | None = Field(description="At the end of the month")
    total: MoneyOut | None
    issued_at: datetime | None
    due_on: date | None


class InvoiceLineOut(_Model):
    kind: LineKind
    plan: str
    first_day: date
    last_day: date
    quantity: int = Field(description="Blocks of 1,000 active series, or planner seats; 1 for the plan's fee")
    unit_price: MoneyOut = Field(description="Of a whole month")
    amount: MoneyOut

    @classmethod
    def of(cls, line: Line) -> Self:
        return cls(
            kind=line.kind,
            plan=line.plan,
            first_day=line.first_day,
            last_day=line.last_day,
            quantity=line.quantity,
            unit_price=MoneyOut.of(line.unit_price),
            amount=MoneyOut.of(line.amount),
        )


class InvoiceDetailOut(InvoiceOut):
    active_series_peak: int | None = Field(description="The month's largest daily count")
    active_series_limit: int | None = Field(description="The month's largest limit: what the peak is compared with")
    planner_seats_limit: int | None = Field(description="With the seats sold beyond the plan's")
    lines: list[InvoiceLineOut] = Field(description="They add up to the total")


def _shown(invoice: Invoice) -> InvoiceOut:
    return InvoiceOut(
        id=invoice.id,
        month=f"{invoice.month:%Y-%m}",
        status=invoice.status,
        review_reason=invoice.review_reason,
        plan=invoice.plan,
        total=None if invoice.total is None else MoneyOut.of(invoice.total),
        issued_at=invoice.issued_at,
        due_on=invoice.due_on,
    )


@router.get("/invoices", dependencies=[Depends(require_permission(Permission.BILLING_MANAGE))])
@raises()
async def list_invoices(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[InvoiceOut]:
    """The tenant's invoices, the newest month first: one a month since the first month of its billing terms. A tenant
    without terms has none."""
    found, cursor = await billed.list_invoices(database, identity.tenant, page)
    return CursorPage[InvoiceOut](items=[_shown(one) for one in found], next_cursor=cursor)


@router.get("/invoices/{invoice_id}", dependencies=[Depends(require_permission(Permission.BILLING_MANAGE))])
@raises(InvoiceNotFound)
async def read_invoice(invoice_id: UUID, identity: Identity, database: Database) -> InvoiceDetailOut:
    """An invoice with what it is made of: the plan's fee by day, the active series above the limit, in blocks of
    1,000, and the planner seats sold beyond the plan's."""
    invoice = await billed.get_invoice(database, identity.tenant, invoice_id)
    return InvoiceDetailOut(
        **_shown(invoice).model_dump(),
        active_series_peak=invoice.series_peak,
        active_series_limit=invoice.series_limit,
        planner_seats_limit=invoice.seats_limit,
        lines=[InvoiceLineOut.of(line) for line in invoice.lines],
    )
