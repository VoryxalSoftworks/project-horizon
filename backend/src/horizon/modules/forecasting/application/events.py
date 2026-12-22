"""A tenant's events: recorded, listed and deleted through the API, read by its runs (04 §5.1; #98)."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit_api
from horizon.modules.catalog import api as catalog
from horizon.modules.forecasting.domain.errors import EventNotFound, TooManyEvents, UnknownLocations
from horizon.modules.forecasting.domain.events import MAX_ACTIVE, EventKind, EventRecord, check_event
from horizon.modules.forecasting.infrastructure import events_table

EVENT = "event"  # the audit target's type
SHOWN_CODES = 10  # unknown location codes an answer lists


async def record_event_in(
    connection: AsyncConnection,
    context: TenantContext,
    kind: EventKind,
    name: str,
    starts_on: date,
    ends_on: date,
    location_codes: tuple[str, ...],
    *,
    actor: audit_api.Actor,
) -> EventRecord:
    """Record an event in the caller's transaction. Raises InvalidEvent, UnknownLocations or TooManyEvents."""
    check_event(name, starts_on, ends_on, location_codes)
    if location_codes:
        unknown = await catalog.unknown_location_codes_in(connection, location_codes)
        if unknown:
            shown = ", ".join(unknown[:SHOWN_CODES])
            raise UnknownLocations(f"{len(unknown)} location codes are not in master data: {shown}")
    await events_table.lock_events(connection, context.tenant_id)
    if await events_table.count_active(connection) >= MAX_ACTIVE:
        raise TooManyEvents(f"a tenant has at most {MAX_ACTIVE} events; delete past ones first")
    event = await events_table.insert_event(
        connection, context.tenant_id, uuid7(), kind, name, starts_on, ends_on, location_codes
    )
    details: dict[str, str | int | None] = {
        "kind": kind.value,
        "starts_on": starts_on.isoformat(),
        "ends_on": ends_on.isoformat(),
        "locations": len(location_codes),
    }  # the name is the tenant's text: never in the audit details
    await audit_api.record(
        connection, context.tenant_id, actor, "event.recorded", target=(EVENT, event.id), details=details
    )
    return event


async def list_events(
    unit_of_work: UnitOfWork, context: TenantContext, first: date | None, last: date | None, page: PageParams
) -> tuple[list[EventRecord], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await events_table.read_events(connection, first, last, page)


async def get_event(unit_of_work: UnitOfWork, context: TenantContext, event_id: UUID) -> EventRecord:
    async with unit_of_work.transaction(context) as connection:
        event = await events_table.get_event(connection, event_id)
    if event is None:
        raise EventNotFound("no such event")
    return event


async def delete_event(
    unit_of_work: UnitOfWork, context: TenantContext, event_id: UUID, *, actor: audit_api.Actor
) -> None:
    """Delete an event; deleting it again changes nothing. Runs whose as-of date came first still read it."""
    async with unit_of_work.transaction(context) as connection:
        before = await events_table.get_event(connection, event_id)
        if before is None:
            raise EventNotFound("no such event")
        if await events_table.delete_event(connection, event_id):
            await audit_api.record(connection, context.tenant_id, actor, "event.deleted", target=(EVENT, event_id))
