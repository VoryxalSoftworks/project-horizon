"""The `billing.subscriptions`, `billing.usage_daily` and `billing.usage_warnings` tables (migrations b7d41e9c2a65
and 5a8d2f6c9b14)."""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Integer,
    MetaData,
    SmallInteger,
    Table,
    Text,
    Uuid,
    case,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.billing.domain.usage import Meter, Subscription, UsageWarning

_metadata = MetaData(schema="billing")

subscriptions = Table(
    "subscriptions",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan", Text, nullable=False),
    Column("active_series_limit", Integer),
    Column("planner_seats_limit", Integer),
    Column("frozen_plan_years", SmallInteger),
    Column("since", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
)
usage_daily = Table(
    "usage_daily",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("meter", Text, primary_key=True),
    Column("day", Date, primary_key=True),
    Column("quantity", BigInteger, nullable=False),
    Column("recorded_at", DateTime(timezone=True)),
)
usage_warnings = Table(
    "usage_warnings",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("meter", Text, primary_key=True),
    Column("month", Date, primary_key=True),
    Column("threshold", SmallInteger, primary_key=True),
    Column("quantity", BigInteger, nullable=False),
    Column("limit", BigInteger, nullable=False),
    Column("raised_at", DateTime(timezone=True)),
)


async def get_subscription(connection: AsyncConnection) -> Subscription | None:
    row = (await connection.execute(select(subscriptions))).mappings().first()
    if row is None:
        return None
    return Subscription(
        row["plan"],
        row["active_series_limit"],
        row["since"],
        row["frozen_plan_years"],
        row["planner_seats_limit"],
        row["updated_at"],
    )


async def lock_subscription(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Hold the tenant's subscription until the transaction ends, before its first plan too: changes come one by one."""
    await connection.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"billing.plan:{tenant_id}", 0))))


async def put_subscription(
    connection: AsyncConnection,
    tenant_id: UUID,
    plan: str,
    active_series_limit: int | None,
    planner_seats_limit: int | None,
    frozen_plan_years: int | None,
) -> Subscription:
    values = {
        "plan": plan,
        "active_series_limit": active_series_limit,
        "planner_seats_limit": planner_seats_limit,
        "frozen_plan_years": frozen_plan_years,
    }
    statement = insert(subscriptions).values(tenant_id=tenant_id, **values)
    statement = statement.on_conflict_do_update(
        index_elements=["tenant_id"],
        set_={
            **values,
            "since": case(
                (subscriptions.c.plan == plan, subscriptions.c.since), else_=func.now()
            ),  # on this plan since
            "updated_at": func.clock_timestamp(),  # not the transaction's start: it is the version
        },
    )
    await connection.execute(statement)
    found = await get_subscription(connection)
    assert found is not None  # just written, in this transaction
    return found


async def record_day(connection: AsyncConnection, tenant_id: UUID, meter: Meter, day: date, quantity: int) -> int:
    """Record the day's quantity unless the day has one, and return the day's record: the first write wins."""
    await connection.execute(
        insert(usage_daily)
        .values(tenant_id=tenant_id, meter=meter.value, day=day, quantity=quantity)
        .on_conflict_do_nothing(index_elements=["tenant_id", "meter", "day"])
    )
    query = select(usage_daily.c.quantity).where(usage_daily.c.meter == meter.value, usage_daily.c.day == day)
    kept: int = (await connection.execute(query)).scalar_one()
    return kept


async def days_of(connection: AsyncConnection, meter: Meter, start: date, end: date) -> list[tuple[date, int]]:
    """The meter's records from `start` up to `end` (excluded), by day."""
    query = (
        select(usage_daily.c.day, usage_daily.c.quantity)
        .where(usage_daily.c.meter == meter.value, usage_daily.c.day >= start, usage_daily.c.day < end)
        .order_by(usage_daily.c.day)
    )
    return [(row.day, row.quantity) for row in await connection.execute(query)]


async def raise_warning(
    connection: AsyncConnection, tenant_id: UUID, meter: Meter, month: date, threshold: int, quantity: int, limit: int
) -> bool:
    """Record the month's warning at `threshold` unless it was raised, and say whether this raised it."""
    result = await connection.execute(
        insert(usage_warnings)
        .values(
            tenant_id=tenant_id, meter=meter.value, month=month, threshold=threshold, quantity=quantity, limit=limit
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "meter", "month", "threshold"])
    )
    return result.rowcount == 1


async def warnings_of(connection: AsyncConnection, meter: Meter, month: date) -> list[UsageWarning]:
    """The month's warnings, by threshold."""
    query = (
        select(
            usage_warnings.c.threshold, usage_warnings.c.quantity, usage_warnings.c.limit, usage_warnings.c.raised_at
        )
        .where(usage_warnings.c.meter == meter.value, usage_warnings.c.month == month)
        .order_by(usage_warnings.c.threshold)
    )
    return [
        UsageWarning(row.threshold, row.quantity, row.limit, row.raised_at) for row in await connection.execute(query)
    ]


async def expire(connection: AsyncConnection, clock: datetime) -> tuple[int, int, int]:
    """Delete the records, warnings and invoices past their retention (migration d4f8a1c36b72). How many of each."""
    query = text("SELECT days, warnings, invoices FROM billing.expire_usage(:clock)")
    row = (await connection.execute(query, {"clock": clock})).one()
    return int(row.days), int(row.warnings), int(row.invoices)
