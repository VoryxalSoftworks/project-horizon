"""The transactional outbox: domain events written in the transaction that causes them (02-data-platform §6).

A module writes an event on the connection of its own change, so the change and its event are both kept or
neither is. The dispatcher (`horizon.core.workflows.outbox_dispatch`) delivers pending events later, at least
once, oldest first per tenant, to each `Consumer` of the event's topic. A consumer makes its effect once by
calling `first_delivery` in the transaction of that effect. Events carry ids, versions and counts, never a value
the tenant entered.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Text, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext

TOPIC = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+")
type Payload = Mapping[str, str | int | float | bool | None]

outbox = Table(
    "outbox",
    MetaData(schema="core"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("event_id", Uuid, primary_key=True),
    Column("topic", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True)),
    Column("dispatched_at", DateTime(timezone=True)),
    Column("parked_at", DateTime(timezone=True)),
    Column("failure", Text),
)


@dataclass(frozen=True, slots=True)
class Event:
    """An event as a consumer gets it."""

    event_id: UUID
    topic: str
    payload: Payload
    created_at: datetime


type Handler = Callable[[TenantContext, Event], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Consumer:
    """What a module does with the events of one topic. `name` (`planning.on_run_completed`) records which events
    it took (`first_delivery`). A handler that raises is retried, and the event parked once retries run out."""

    name: str
    topic: str
    handle: Handler

    def __post_init__(self) -> None:
        if not TOPIC.fullmatch(self.name) or not TOPIC.fullmatch(self.topic):
            raise ValueError("a consumer and a topic are named like 'forecasting.run_completed'")


async def write_event(
    connection: AsyncConnection, context: TenantContext, event_id: UUID, topic: str, payload: Payload
) -> bool:
    """Write the event `topic` (`forecasting.run_completed`) on `connection`, in the caller's transaction.

    `event_id` names the event: writing the same id again changes nothing and returns `False`, so a retried
    step that repeats its transaction never emits twice. Derive it from what the event is about (a run id).
    """
    if not TOPIC.fullmatch(topic):
        raise ValueError("a topic is named like 'forecasting.run_completed'")
    statement = (
        pg_insert(outbox)
        .values(tenant_id=context.tenant_id, event_id=event_id, topic=topic, payload=dict(payload))
        .on_conflict_do_nothing(index_elements=["tenant_id", "event_id"])
    )
    result = await connection.execute(statement)
    return result.rowcount == 1


async def first_delivery(connection: AsyncConnection, context: TenantContext, consumer: Consumer, event: Event) -> bool:
    """Record that `consumer` took `event`, on the connection of its effect: `False` for an event it took already,
    so a repeated delivery has one effect when the consumer makes it only on `True`."""
    recorded = await connection.execute(
        text(
            "INSERT INTO core.consumed_events (tenant_id, consumer, event_id) "
            "VALUES (:tenant_id, :consumer, :event_id) ON CONFLICT DO NOTHING"
        ),
        {"tenant_id": context.tenant_id, "consumer": consumer.name, "event_id": event.event_id},
    )
    return recorded.rowcount == 1


__all__ = ["TOPIC", "Consumer", "Event", "Handler", "Payload", "first_delivery", "outbox", "write_event"]
