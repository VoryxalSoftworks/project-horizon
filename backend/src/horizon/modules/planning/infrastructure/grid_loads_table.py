"""`planning.grid_loads` (migration 8d3f6b2e9a71): the runs and hierarchy versions the grid has in ClickHouse; and
`planning.grid_load_failures`: the loads that failed for good. Every function runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Integer,
    Interval,
    MetaData,
    Table,
    Text,
    Uuid,
    func,
    select,
    type_coerce,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.planning.domain.grid import Bucket

grid_loads = Table(
    "grid_loads",
    MetaData(schema="planning"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("kind", Text, primary_key=True),
    Column("target_id", Uuid, primary_key=True),
    Column("rows", BigInteger, nullable=False),
    Column("first_period", Date),
    Column("periods", Integer),
    Column("bucket", Text),
    Column("loaded_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
grid_load_failures = Table(
    "grid_load_failures",
    MetaData(schema="planning"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("code", Text, nullable=False),
    Column("failed_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
RUN, HIERARCHY = "run", "hierarchy"


@dataclass(frozen=True, slots=True)
class RunPeriods:
    first: date
    periods: int
    bucket: Bucket


async def get_run_periods(connection: AsyncConnection, run_id: UUID) -> RunPeriods | None:
    """The periods of a loaded run; None when it is not loaded."""
    query = select(grid_loads.c.first_period, grid_loads.c.periods, grid_loads.c.bucket).where(
        grid_loads.c.kind == RUN, grid_loads.c.target_id == run_id
    )
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else RunPeriods(row.first_period, row.periods, Bucket(row.bucket))


async def loaded_hierarchies(connection: AsyncConnection, version_ids: Collection[UUID]) -> set[UUID]:
    query = select(grid_loads.c.target_id).where(
        grid_loads.c.kind == HIERARCHY, grid_loads.c.target_id.in_(version_ids)
    )
    return set((await connection.execute(query)).scalars())


async def since_failure(connection: AsyncConnection, plan_version_id: UUID) -> timedelta | None:
    """How long ago a load of the plan version last failed for good, by the database's clock, which stamped it. It may
    have been loaded since."""
    query = select(type_coerce(func.now() - grid_load_failures.c.failed_at, Interval)).where(
        grid_load_failures.c.plan_version_id == plan_version_id
    )
    age: timedelta | None = (await connection.execute(query)).scalar()
    return age


async def record_failure(connection: AsyncConnection, tenant_id: UUID, plan_version_id: UUID, code: str) -> None:
    statement = insert(grid_load_failures).values(tenant_id=tenant_id, plan_version_id=plan_version_id, code=code)
    again = {"code": code, "failed_at": func.now()}
    keys = ["tenant_id", "plan_version_id"]
    await connection.execute(statement.on_conflict_do_update(index_elements=keys, set_=again))


async def record_run(
    connection: AsyncConnection, tenant_id: UUID, run_id: UUID, series: int, periods: RunPeriods
) -> None:
    values = {"first_period": periods.first, "periods": periods.periods, "bucket": periods.bucket.value}
    await _record(connection, tenant_id, RUN, run_id, series, **values)


async def record_hierarchy(connection: AsyncConnection, tenant_id: UUID, version_id: UUID, members: int) -> None:
    await _record(connection, tenant_id, HIERARCHY, version_id, members)


async def _record(
    connection: AsyncConnection, tenant_id: UUID, kind: str, target_id: UUID, rows: int, **values: object
) -> None:
    """Once per target: a repeated load records nothing more."""
    statement = insert(grid_loads).values(tenant_id=tenant_id, kind=kind, target_id=target_id, rows=rows, **values)
    await connection.execute(statement.on_conflict_do_nothing())
