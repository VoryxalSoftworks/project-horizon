"""The transactional outbox: domain events written in the transaction that causes them (02-data-platform §6).

A module writes an event on the connection of its own change, so the change and its event are both kept or
neither is. A dispatcher delivers pending events later, at least once; consumers are idempotent by `event_id`.
Events carry ids, versions and counts, never a value the tenant entered.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import Column, DateTime, MetaData, Table, Text, Uuid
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
)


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


__all__ = ["TOPIC", "Payload", "outbox", "write_event"]
