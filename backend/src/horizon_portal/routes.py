"""The portal's routes, `/portal/v1` (09-api-design §2): the customers that let a person in, and the forecasts that they
sent to the person's supplier. A customer who did not, or not any more, is not told apart from one that does not exist.

Nothing here filters by supplier or by customer: the database's functions answer what the person may read."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.errors import InvalidCursor
from horizon.core.http.pagination import MAX_CURSOR, CursorPage, decode_cursor, encode_cursor, query_digest
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.suppliers import api as suppliers
from horizon_portal.identity import Person, Tenant, person

PREFIX = "/portal/v1"
PAGE = 200  # lines
MAX_PLACE = 2**31 - 1  # of the column
router = APIRouter(prefix=PREFIX, dependencies=[Depends(person)])


def _unit_of_work(request: Request) -> UnitOfWork:
    unit_of_work = request.app.state.unit_of_work
    if not isinstance(unit_of_work, UnitOfWork):
        raise RuntimeError("the portal runs with a database: set HORIZON_PG_*")
    return unit_of_work


Database = Annotated[UnitOfWork, Depends(_unit_of_work)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CustomerOut(_Model):
    tenant_id: UUID
    customer: str
    supplier: str = Field(description="As the customer calls the supplier that the person reads for")
    accepted: bool = Field(description="False: an invitation that waits, until `answer_by`")
    answer_by: datetime
    ends_at: datetime = Field(description="When the access ends by itself")


class CustomersOut(_Model):
    customers: list[CustomerOut] = Field(description="By name, at most 50")


class ForecastOut(_Model):
    id: UUID
    name: str
    by_location: bool = Field(description="Whether a line is of one location, or of all that count added up")
    periods: list[date] = Field(description="The first day of each period")
    until: date = Field(description="The day after the last period")
    lines: int
    plan_published_at: datetime
    sent_at: datetime

    @classmethod
    def of(cls, copy: suppliers.SentCopy) -> ForecastOut:
        *periods, until = copy.starts
        return cls(
            id=copy.id,
            name=copy.name,
            by_location=copy.by_location,
            periods=periods,
            until=until,
            lines=copy.lines,
            plan_published_at=copy.plan_published_at,
            sent_at=copy.sent_at,
        )


class ForecastsOut(_Model):
    forecasts: list[ForecastOut] = Field(description="The newest first: one of each kind that the customer sends")


class LineOut(_Model):
    place: int
    item_code: str
    own_code: str | None = Field(description="The supplier's own code of the item")
    description: str | None
    unit: str | None
    location_code: str | None
    location_name: str | None
    quantities: list[float] = Field(description="Expected demand, one for each period, in the item's unit. No order")

    @classmethod
    def of(cls, one: suppliers.CopyLine) -> LineOut:
        return cls(**{**{name: getattr(one, name) for name in cls.model_fields}, "quantities": list(one.quantities)})


@router.get("/customers")
@raises()
async def list_customers(who: Person, database: Database) -> CustomersOut:
    """The customers that let the person in, and those whose invitation waits."""
    found = await suppliers.portal.customers(database, who)
    return CustomersOut(
        customers=[CustomerOut(**{name: getattr(one, name) for name in CustomerOut.model_fields}) for one in found]
    )


@router.post("/customers/{tenant_id}:accept", status_code=204, response_class=Response)
@audited("supplier_person.accepted")
@raises(suppliers.SupplierAccessNotFound)
async def accept_invitation(who: Person, tenant: Tenant, database: Database) -> Response:
    """Accept the customer's invitation. A second time changes nothing."""
    if not await suppliers.portal.accept(database, tenant, who):
        raise suppliers.SupplierAccessNotFound("no invitation of this customer waits")
    return Response(status_code=204)


@router.get("/customers/{tenant_id}/forecasts")
@raises()
async def list_forecasts(who: Person, tenant: Tenant, database: Database) -> ForecastsOut:
    """What the customer sent to the person's supplier and did not withdraw. Empty without access."""
    return ForecastsOut(forecasts=[ForecastOut.of(one) for one in await suppliers.portal.copies(database, tenant, who)])


@router.get("/customers/{tenant_id}/forecasts/{forecast_id}")
@audited("supplier_copy.opened")
@raises(suppliers.SupplierCopyNotFound)
async def open_forecast(forecast_id: UUID, who: Person, tenant: Tenant, database: Database) -> ForecastOut:
    """One of them. The customer sees when each person opened it for the first time."""
    if await suppliers.portal.mark_opened(database, tenant, who, forecast_id):
        for one in await suppliers.portal.copies(database, tenant, who):
            if one.id == forecast_id:
                return ForecastOut.of(one)
    raise suppliers.SupplierCopyNotFound("no such forecast")


@router.get("/customers/{tenant_id}/forecasts/{forecast_id}/lines")
@raises(InvalidCursor)
async def list_forecast_lines(
    forecast_id: UUID,
    who: Person,
    tenant: Tenant,
    database: Database,
    limit: Annotated[int, Query(ge=1, le=PAGE)] = PAGE,
    cursor: Annotated[str | None, Query(min_length=1, max_length=MAX_CURSOR)] = None,
) -> CursorPage[LineOut]:
    """The numbers, in their order. None once the forecast was replaced or withdrawn, also between two pages."""
    query = query_digest("portal.lines", str(tenant.tenant_id), str(forecast_id))
    after = 0
    if cursor is not None:
        [place] = decode_cursor(cursor, query, [int])
        after = int(str(place))
        if not 0 <= after <= MAX_PLACE:
            raise InvalidCursor("the cursor is not valid for this list")
    found, more = await suppliers.portal.lines(database, tenant, who, forecast_id, after=after, limit=limit)
    lines = [LineOut.of(one) for one in found]
    return CursorPage(items=lines, next_cursor=encode_cursor(query, [lines[-1].place]) if more else None)
