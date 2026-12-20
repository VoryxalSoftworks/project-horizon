"""`forecasting.events`: a tenant's events, under its RLS. Rows are inserted and soft-deleted, never changed."""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    Column,
    Date,
    DateTime,
    MetaData,
    RowMapping,
    Table,
    Text,
    Uuid,
    func,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.forecasting.domain.events import EventKind, EventRecord

metadata = MetaData(schema="forecasting")
events = Table(
    "events",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("starts_on", Date, nullable=False),
    Column("ends_on", Date, nullable=False),
    Column("location_codes", ARRAY(Text), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("deleted_at", DateTime(timezone=True)),
)


def _record(row: RowMapping) -> EventRecord:
    return EventRecord(
        id=row["id"],
        kind=EventKind(row["kind"]),
        name=row["name"],
        starts_on=row["starts_on"],
        ends_on=row["ends_on"],
        location_codes=tuple(row["location_codes"]),
        recorded_at=row["recorded_at"],
        deleted_at=row["deleted_at"],
    )


async def lock_events(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Let one create of the tenant's events count and insert at a time, until this transaction ends, so two
    creates at once cannot pass the limit together."""
    key = f"forecasting.events:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def count_active(connection: AsyncConnection) -> int:
    query = select(func.count()).select_from(events).where(events.c.deleted_at.is_(None))
    return int((await connection.execute(query)).scalar_one())


async def insert_event(
    connection: AsyncConnection,
    tenant_id: UUID,
    event_id: UUID,
    kind: EventKind,
    name: str,
    starts_on: date,
    ends_on: date,
    location_codes: tuple[str, ...],
) -> EventRecord:
    row = (
        (
            await connection.execute(
                events.insert()
                .values(
                    tenant_id=tenant_id,
                    id=event_id,
                    kind=kind.value,
                    name=name,
                    starts_on=starts_on,
                    ends_on=ends_on,
                    location_codes=list(location_codes),
                    recorded_at=func.clock_timestamp(),  # after the lock: close to the commit
                )
                .returning(*events.c)
            )
        )
        .mappings()
        .one()
    )
    return _record(row)


async def get_event(connection: AsyncConnection, event_id: UUID) -> EventRecord | None:
    row = (await connection.execute(select(events).where(events.c.id == event_id))).mappings().one_or_none()
    return None if row is None else _record(row)


async def delete_event(connection: AsyncConnection, event_id: UUID) -> bool:
    """Mark the event deleted now; True only for the call that deleted it, so two at once audit once."""
    deleted = await connection.execute(
        update(events)
        .where(events.c.id == event_id, events.c.deleted_at.is_(None))
        .values(deleted_at=func.clock_timestamp())
        .returning(events.c.id)
    )
    return deleted.first() is not None


async def read_events(
    connection: AsyncConnection, first: date | None, last: date | None, page: PageParams
) -> tuple[list[EventRecord], str | None]:
    """One page of the tenant's events that are not deleted and touch `first`..`last`, by first day."""
    query = select(events).where(events.c.deleted_at.is_(None))
    if first is not None:
        query = query.where(events.c.ends_on >= first)
    if last is not None:
        query = query.where(events.c.starts_on <= last)
    rows, cursor = await paginate(
        connection,
        query,
        [events.c.starts_on, events.c.id],
        page,
        query_id=query_digest("forecasting-events", str(first), str(last)),
    )
    return [_record(row._mapping) for row in rows], cursor


async def events_known_at(
    connection: AsyncConnection, known_by: datetime, first: date, last: date
) -> list[EventRecord]:
    """The events that touch `first`..`last` and were known before `known_by`: recorded before it and not deleted
    before it. Events deleted later are among them, as the run saw them."""
    query = select(events).where(
        events.c.recorded_at < known_by,
        events.c.deleted_at.is_(None) | (events.c.deleted_at >= known_by),
        events.c.ends_on >= first,
        events.c.starts_on <= last,
    )
    result = await connection.stream(query.order_by(events.c.starts_on, events.c.id))
    return [_record(row._mapping) async for row in result]
