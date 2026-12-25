"""The tables of the `webhooks` schema (migration 20261225_1500_webhooks). Tenant tables under forced RLS: a
transaction sees only the tenant it is bound to. `api_rt` writes the signing secrets and cannot read them; keeping the
replaced one is the table's trigger's work."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    ColumnElement,
    DateTime,
    LargeBinary,
    MetaData,
    Row,
    SmallInteger,
    Table,
    Text,
    Uuid,
    case,
    delete,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.webhooks.domain.webhooks import (
    FAILING_LIMIT,
    Data,
    Delivery,
    DeliveryStatus,
    Endpoint,
    EventType,
)
from horizon.modules.webhooks.infrastructure.secret_box import SealedSecret

_metadata = MetaData(schema="webhooks")
endpoints = Table(
    "endpoints",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("url", Text, nullable=False),
    Column("events", ARRAY(Text), nullable=False),
    Column("secret", LargeBinary, nullable=False),
    Column("secret_key", LargeBinary, nullable=False),  # the wrapped data key
    Column("previous_secret", LargeBinary),
    Column("previous_secret_key", LargeBinary),
    Column("previous_until", DateTime(timezone=True)),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True)),
    Column("failing_since", DateTime(timezone=True)),
    Column("disabled_at", DateTime(timezone=True)),
)
deliveries = Table(
    "deliveries",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("endpoint_id", Uuid, nullable=False),
    Column("event_id", Uuid, nullable=False),
    Column("event_type", Text, nullable=False),
    Column("event_at", DateTime(timezone=True), nullable=False),
    Column("data", JSONB, nullable=False),
    Column("status", Text, nullable=False),
    Column("attempts", SmallInteger, nullable=False),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False),
    Column("response_status", SmallInteger),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
)
_SHOWN = [
    endpoints.c[name] for name in ("id", "url", "events", "created_by", "created_at", "failing_since", "disabled_at")
]
_PENDING = deliveries.c.status == DeliveryStatus.PENDING.value


# ---- endpoints -------------------------------------------------------------------------------------------- #


async def lock_endpoints(connection: AsyncConnection, tenant_id: UUID) -> None:
    """One endpoint is made at a time per tenant, so their count holds."""
    key = f"webhooks.endpoints:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def count_endpoints(connection: AsyncConnection) -> int:
    return int((await connection.execute(select(func.count(endpoints.c.id)))).scalar_one())


async def insert_endpoint(
    connection: AsyncConnection,
    tenant_id: UUID,
    endpoint_id: UUID,
    *,
    url: str,
    events: Sequence[EventType],
    secret: SealedSecret,
    created_by: str,
) -> Endpoint:
    row = await connection.execute(
        insert(endpoints)
        .values(
            tenant_id=tenant_id,
            id=endpoint_id,
            url=url,
            events=[event.value for event in events],
            secret=secret.data,
            secret_key=secret.wrapped_key,
            created_by=created_by,
        )
        .returning(*_SHOWN)
    )
    return _endpoint(row.one())


async def get_endpoint(connection: AsyncConnection, endpoint_id: UUID) -> Endpoint | None:
    row = (await connection.execute(select(*_SHOWN).where(endpoints.c.id == endpoint_id))).first()
    return None if row is None else _endpoint(row)


async def list_endpoints(connection: AsyncConnection, page: PageParams) -> tuple[list[Endpoint], str | None]:
    rows, cursor = await paginate(
        connection, select(*_SHOWN), [endpoints.c.id], page, query_id=query_digest("webhooks"), descending=True
    )
    return [_endpoint(row) for row in rows], cursor


async def delete_endpoint(connection: AsyncConnection, endpoint_id: UUID) -> str | None:
    """Delete the endpoint and its deliveries. Returns its URL, or None when there is none."""
    found = await connection.execute(delete(endpoints).where(endpoints.c.id == endpoint_id).returning(endpoints.c.url))
    return found.scalar_one_or_none()


async def replace_secret(connection: AsyncConnection, endpoint_id: UUID, secret: SealedSecret) -> bool:
    """Whether there is such an endpoint. The trigger keeps the replaced secret for `SECRET_OVERLAP`."""
    result = await connection.execute(
        update(endpoints).where(endpoints.c.id == endpoint_id).values(secret=secret.data, secret_key=secret.wrapped_key)
    )
    return result.rowcount == 1


async def enable(connection: AsyncConnection, endpoint_id: UUID) -> bool:
    """Whether it was switched off until now."""
    result = await connection.execute(
        update(endpoints)
        .where(endpoints.c.id == endpoint_id, endpoints.c.disabled_at.is_not(None))
        .values(disabled_at=None, failing_since=None)
    )
    return result.rowcount == 1


async def mark_healthy(connection: AsyncConnection, endpoint_id: UUID) -> None:
    await connection.execute(
        update(endpoints)
        .where(endpoints.c.id == endpoint_id, endpoints.c.failing_since.is_not(None))
        .values(failing_since=None)
    )


async def mark_failing(connection: AsyncConnection, endpoint_id: UUID) -> None:
    await connection.execute(
        update(endpoints)
        .where(endpoints.c.id == endpoint_id, endpoints.c.failing_since.is_(None))
        .values(failing_since=func.now())
    )


async def disable_if_failing(connection: AsyncConnection, endpoint_id: UUID) -> bool:
    """Switch the endpoint off when nothing has succeeded for `FAILING_LIMIT`, and end its pending deliveries.
    Whether it did."""
    result = await connection.execute(
        update(endpoints)
        .where(
            endpoints.c.id == endpoint_id,
            endpoints.c.disabled_at.is_(None),
            endpoints.c.failing_since <= func.now() - FAILING_LIMIT,
        )
        .values(disabled_at=func.now())
    )
    if result.rowcount == 0:
        return False
    await connection.execute(
        update(deliveries)
        .where(deliveries.c.endpoint_id == endpoint_id, _PENDING)
        .values(status=DeliveryStatus.FAILED.value, error_code="webhook_disabled", finished_at=func.now())
    )
    return True


def _endpoint(row: Row[Any]) -> Endpoint:
    events = tuple(EventType(event) for event in row.events)
    return Endpoint(row.id, row.url, events, row.created_by, row.created_at, row.failing_since, row.disabled_at)


# ---- deliveries ------------------------------------------------------------------------------------------- #


async def subscribed(connection: AsyncConnection, event: EventType, happened_at: datetime) -> list[UUID]:
    """The endpoints that get an event of this type: switched on, and there when it happened."""
    query = select(endpoints.c.id).where(
        endpoints.c.events.contains([event.value]),
        endpoints.c.disabled_at.is_(None),
        endpoints.c.created_at <= happened_at,
    )
    return list((await connection.execute(query)).scalars())


async def add_deliveries(connection: AsyncConnection, rows: Sequence[dict[str, Any]]) -> None:
    """The table's trigger makes the tenant due."""
    await connection.execute(insert(deliveries).values(rows))


async def list_deliveries(
    connection: AsyncConnection, page: PageParams, *, endpoint_id: UUID | None
) -> tuple[list[Delivery], str | None]:
    query = select(deliveries)
    if endpoint_id is not None:
        query = query.where(deliveries.c.endpoint_id == endpoint_id)
    rows, cursor = await paginate(
        connection,
        query,
        [deliveries.c.id],  # time-ordered (uuid7)
        page,
        query_id=query_digest("webhook-deliveries", str(endpoint_id)),
        descending=True,
    )
    return [_delivery(row) for row in rows], cursor


def _delivery(row: Row[Any]) -> Delivery:
    return Delivery(
        id=row.id,
        endpoint_id=row.endpoint_id,
        event_id=row.event_id,
        type=EventType(row.event_type),
        status=DeliveryStatus(row.status),
        attempts=row.attempts,
        next_attempt_at=row.next_attempt_at if row.finished_at is None else None,
        response_status=row.response_status,
        error_code=row.error_code,
        created_at=row.created_at,
        finished_at=row.finished_at,
    )


@dataclass(frozen=True, slots=True)
class DueDelivery:
    """A delivery that is due, with what its request needs."""

    id: UUID
    endpoint_id: UUID
    attempts: int
    age: timedelta  # since the delivery was made
    event_id: UUID
    type: EventType
    event_at: datetime
    data: Data
    url: str = field(repr=False)
    disabled: bool
    secret: SealedSecret
    previous: SealedSecret | None  # while it still signs


def _is_due() -> ColumnElement[bool]:
    return _PENDING & (deliveries.c.next_attempt_at <= func.now())


async def due_deliveries(
    connection: AsyncConnection, batch: int, *, without: Sequence[UUID] = ()
) -> list[tuple[UUID, UUID]]:
    """Deliveries that are due and their endpoints, except the endpoints `without`. The endpoints take turns, each with
    its longest due first."""
    turn = func.row_number().over(
        partition_by=deliveries.c.endpoint_id, order_by=(deliveries.c.next_attempt_at, deliveries.c.id)
    )
    query = (
        select(deliveries.c.id, deliveries.c.endpoint_id)
        .where(_is_due(), deliveries.c.endpoint_id.not_in(list(without)))
        .order_by(turn, deliveries.c.next_attempt_at, deliveries.c.id)
        .limit(batch)
    )
    return [(row[0], row[1]) for row in await connection.execute(query)]


async def read_due(connection: AsyncConnection, delivery_id: UUID) -> DueDelivery | None:
    """The delivery when it is due; None when it is not, or not any more."""
    overlaps = endpoints.c.previous_until > func.now()
    query = (
        select(
            deliveries,
            (func.now() - deliveries.c.created_at).label("age"),
            endpoints.c.url,
            endpoints.c.disabled_at,
            endpoints.c.secret,
            endpoints.c.secret_key,
            case((overlaps, endpoints.c.previous_secret)).label("previous_secret"),
            case((overlaps, endpoints.c.previous_secret_key)).label("previous_secret_key"),
        )
        .join(
            endpoints,
            (endpoints.c.tenant_id == deliveries.c.tenant_id) & (endpoints.c.id == deliveries.c.endpoint_id),
        )
        .where(deliveries.c.id == delivery_id, _is_due())
    )
    row = (await connection.execute(query)).first()
    if row is None:
        return None
    previous = None if row.previous_secret is None else SealedSecret(row.previous_secret, row.previous_secret_key)
    return DueDelivery(
        id=row.id,
        endpoint_id=row.endpoint_id,
        attempts=row.attempts,
        age=row.age,
        event_id=row.event_id,
        type=EventType(row.event_type),
        event_at=row.event_at,
        data=row.data,
        url=row.url,
        disabled=row.disabled_at is not None,
        secret=SealedSecret(row.secret, row.secret_key),
        previous=previous,
    )


async def count_attempt(connection: AsyncConnection, delivery: DueDelivery, wait: timedelta) -> bool:
    """Count the next attempt and make the one after it due in `wait`. False when another sender took it, or the
    endpoint was deleted or switched off, since `delivery` was read."""
    result = await connection.execute(
        update(deliveries)
        .where(deliveries.c.id == delivery.id, deliveries.c.attempts == delivery.attempts, _is_due())
        .values(attempts=delivery.attempts + 1, next_attempt_at=func.now() + wait)
    )
    return result.rowcount == 1


async def record_failure(
    connection: AsyncConnection, delivery_id: UUID, error_code: str, response_status: int | None
) -> None:
    """Why the last attempt failed; the delivery stays due for the next one."""
    await connection.execute(
        update(deliveries)
        .where(deliveries.c.id == delivery_id, _PENDING)
        .values(error_code=error_code, response_status=response_status)
    )


async def finish(
    connection: AsyncConnection,
    delivery_id: UUID,
    status: DeliveryStatus,
    *,
    error_code: str | None = None,
    response_status: int | None = None,
) -> bool:
    """End the delivery. False when it had ended."""
    result = await connection.execute(
        update(deliveries)
        .where(deliveries.c.id == delivery_id, _PENDING)
        .values(
            status=status.value,
            error_code=error_code,
            response_status=func.coalesce(response_status, deliveries.c.response_status),
            finished_at=func.now(),
        )
    )
    return result.rowcount == 1


async def next_due(connection: AsyncConnection) -> tuple[datetime | None, datetime | None]:
    """When the tenant's next delivery is due, and when its oldest was made. None where there is none."""
    due = select(func.min(deliveries.c.next_attempt_at)).where(_PENDING)
    oldest = select(func.min(deliveries.c.created_at))
    row = (await connection.execute(select(due.scalar_subquery(), oldest.scalar_subquery()))).one()
    return row[0], row[1]


async def delete_older(connection: AsyncConnection, keep: timedelta, batch: int) -> int:
    """Delete at most `batch` deliveries older than `keep`. Returns how many."""
    old = select(deliveries.c.id).where(deliveries.c.created_at < func.now() - keep).order_by(deliveries.c.created_at)
    result = await connection.execute(delete(deliveries).where(deliveries.c.id.in_(old.limit(batch))))
    return result.rowcount
