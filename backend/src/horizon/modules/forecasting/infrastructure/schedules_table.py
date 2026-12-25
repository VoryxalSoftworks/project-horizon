"""The `forecasting.run_schedules` table (migration 9e3c1a7b5d20): one schedule per tenant and scope."""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    MetaData,
    RowMapping,
    SmallInteger,
    Table,
    Text,
    Time,
    Uuid,
    delete,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate
from horizon.core.recurrence import Recurrence
from horizon.modules.forecasting.domain.schedules import RunSchedule

run_schedules = Table(
    "run_schedules",
    MetaData(schema="forecasting"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("scope", Text, primary_key=True),
    Column("every", Text, nullable=False),
    Column("weekday", SmallInteger),
    Column("at_time", Time, nullable=False),
    Column("time_zone", Text, nullable=False),
    Column("paused", Boolean, nullable=False),
    Column("created_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
    Column("saved_by", Text),
)


async def put_schedule(
    connection: AsyncConnection,
    tenant_id: object,
    scope: str,
    recurrence: Recurrence,
    paused: bool,
    saved_by: str | None,
) -> RunSchedule:
    values = {
        "every": recurrence.every,
        "weekday": recurrence.weekday,
        "at_time": recurrence.at,
        "time_zone": recurrence.time_zone,
        "paused": paused,
        "saved_by": saved_by,
    }
    statement = (
        insert(run_schedules)
        .values(tenant_id=tenant_id, scope=scope, **values)
        .on_conflict_do_update(index_elements=["tenant_id", "scope"], set_=values | {"updated_at": func.now()})
        .returning(run_schedules)
    )
    return _record((await connection.execute(statement)).mappings().one())


async def count_schedules(connection: AsyncConnection) -> int:
    return int((await connection.execute(select(func.count()).select_from(run_schedules))).scalar_one())


async def get_schedule(connection: AsyncConnection, scope: str) -> RunSchedule | None:
    row = (await connection.execute(select(run_schedules).where(run_schedules.c.scope == scope))).mappings().first()
    return None if row is None else _record(row)


async def list_schedules(connection: AsyncConnection, page: PageParams) -> tuple[list[RunSchedule], str | None]:
    """One page of the tenant's schedules, by scope (the primary key's range after `tenant_id`)."""
    rows, cursor = await paginate(
        connection, select(run_schedules), [run_schedules.c.scope], page, query_id="forecast-schedules"
    )
    return [_record(row._mapping) for row in rows], cursor


async def delete_schedule(connection: AsyncConnection, scope: str) -> bool:
    found = await connection.execute(delete(run_schedules).where(run_schedules.c.scope == scope))
    return found.rowcount > 0


def _record(row: RowMapping) -> RunSchedule:
    recurrence = Recurrence(row["every"], row["at_time"], row["time_zone"], row["weekday"])
    return RunSchedule(row["scope"], recurrence, row["paused"], row["updated_at"], row["saved_by"])
