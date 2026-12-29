"""`audit.events` (migration 20261212_0500_audit) and its insert and reads, each inside a tenant transaction.

The table is partitioned by month of `occurred_at`. The runtimes have no UPDATE or DELETE on it, and the worker
no SELECT, so the insert returns nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    LargeBinary,
    MetaData,
    Row,
    SmallInteger,
    Table,
    Text,
    Uuid,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.ids import uuid7
from horizon.core.logging import current_trace_id, request_id_var
from horizon.modules.audit.domain.event import Actor, ActorType, Detail, Event, HashFormat

# No primary key here: SQLAlchemy would read `occurred_at` back after an insert, which needs SELECT.
events = Table(
    "events",
    MetaData(schema="audit"),
    Column("tenant_id", Uuid, nullable=False),
    Column("id", Uuid, nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("actor_type", Text, nullable=False),
    Column("actor_id", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("target_type", Text, nullable=False),
    Column("target_id", Text, nullable=False),
    Column("details", JSONB, nullable=False),
    Column("request_id", Text),
    Column("trace_id", Text),
    Column("ip", INET),
    Column("user_agent", Text),
    # The database writes these three at the insert (migration 20261226_2000_audit_address_retention).
    Column("address_salt", LargeBinary),
    Column("address_proof", LargeBinary),
    Column("hash_format", SmallInteger, nullable=False),
)


@dataclass(frozen=True, slots=True)
class EventFilter:
    since: datetime | None = None  # inclusive
    until: datetime | None = None  # exclusive
    action: str | None = None
    actor_id: str | None = None
    target_id: str | None = None


async def insert_event(
    connection: AsyncConnection,
    tenant_id: UUID,
    actor: Actor,
    action: str,
    target_type: str,
    target_id: str,
    details: Mapping[str, Detail],
) -> UUID:
    event_id = uuid7()
    await connection.execute(
        insert(events).values(
            tenant_id=tenant_id,
            id=event_id,
            actor_type=actor.type.value,
            actor_id=actor.id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details=dict(details),
            request_id=request_id_var.get(),
            trace_id=current_trace_id(),
            ip=actor.ip,
            user_agent=actor.user_agent,
        )
    )
    return event_id


async def read_events(
    connection: AsyncConnection, wanted: EventFilter, page: PageParams
) -> tuple[list[Event], str | None]:
    """One page of the bound tenant's events, the newest first."""
    query = select(events)
    if wanted.since is not None:
        query = query.where(events.c.occurred_at >= wanted.since)
    if wanted.until is not None:
        query = query.where(events.c.occurred_at < wanted.until)
    for column, value in (
        (events.c.action, wanted.action),
        (events.c.actor_id, wanted.actor_id),
        (events.c.target_id, wanted.target_id),
    ):
        if value is not None:
            query = query.where(column == value)
    rows, cursor = await paginate(
        connection,
        query,
        [events.c.occurred_at, events.c.id],
        page,
        query_id=query_digest("audit-events", repr(wanted)),
        descending=True,
    )
    return [_event(row) for row in rows], cursor


async def read_between(connection: AsyncConnection, since: datetime, until: datetime) -> list[Event]:
    """The bound tenant's events from `since` (inclusive) to `until` (exclusive), in key order."""
    query = (
        select(events)
        .where(events.c.occurred_at >= since, events.c.occurred_at < until)
        .order_by(events.c.occurred_at, events.c.id)
    )
    return [_event(row) for row in await connection.execute(query)]


async def first_event_at(connection: AsyncConnection) -> datetime | None:
    """When the bound tenant's first event happened: its `tenant.created`, for a tenant made since #10."""
    value: datetime | None = (await connection.execute(select(func.min(events.c.occurred_at)))).scalar_one()
    return value


async def has_partition(connection: AsyncConnection, at: datetime) -> bool:
    """Whether the log still has the month of `at`."""
    query = text(
        "SELECT EXISTS (SELECT 1 FROM audit.event_months() m "
        "WHERE coalesce(m.from_at <= :at, true) AND coalesce(m.until_at > :at, true))"
    )
    return bool((await connection.execute(query, {"at": at})).scalar_one())


async def drop_expired_month(connection: AsyncConnection, clock: datetime) -> tuple[str, date | None]:
    """Drop the oldest month past its retention (migration e2b7f4a91c60). What it did, and the month that went."""
    query = text("SELECT outcome, month FROM audit.drop_expired_month(:clock)")
    row = (await connection.execute(query, {"clock": clock})).one()
    return str(row.outcome), row.month


async def clear_addresses(connection: AsyncConnection, max_rows: int, clock: datetime) -> tuple[str, int]:
    """Clear the bound tenant's oldest addresses past their 6 months (migration b5f1d2c7a983). What it did: `cleared`,
    also when nothing was due, or `held`; and how many events it cleared."""
    query = text("SELECT outcome, cleared FROM audit.clear_addresses(:max_rows, :clock)")
    row = (await connection.execute(query, {"max_rows": max_rows, "clock": clock})).one()
    return str(row.outcome), int(row.cleared)


def _event(row: Row[Any]) -> Event:
    return Event(
        id=row.id,
        occurred_at=row.occurred_at,
        actor_type=ActorType(row.actor_type),
        actor_id=row.actor_id,
        action=row.action,
        target_type=row.target_type,
        target_id=row.target_id,
        details=row.details,
        request_id=row.request_id,
        trace_id=row.trace_id,
        ip=None if row.ip is None else str(row.ip),
        user_agent=row.user_agent,
        address_salt=row.address_salt,
        address_proof=row.address_proof,
        hash_format=HashFormat(row.hash_format),
    )
