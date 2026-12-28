"""`planning.grid_loads` (migrations 8d3f6b2e9a71, 3f9c1d7a5e28 and 4c7e2a9d5b13): the runs and hierarchy
versions the grid has in ClickHouse; and `planning.grid_load_failures`: the loads that failed for good. Every function
runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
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
    or_,
    select,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.planning.domain.demand_types import DemandType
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
    Column("demand_types", ARRAY(Text)),  # null: loaded before they were recorded
    Column("by_code", Boolean, nullable=False),
    Column("history", BigInteger),  # the run's series with a last year in `history_series_by_code`; null: not loaded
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
    demand_types: tuple[DemandType, ...]
    by_code: bool  # which of the two tables its forecast is in
    history: bool = False  # whether what its series sold in the last year is loaded too

    @property
    def forecast_table(self) -> str:
        """The table with the run's forecast, one row per series: ordered by code, or by a hash of the codes."""
        return "forecast_series_by_code" if self.by_code else "forecast_series"


async def get_run_periods(connection: AsyncConnection, run_id: UUID) -> RunPeriods | None:
    """The periods and the demand types of a loaded run; None when it is not loaded, or was before its types were
    recorded: loading it again records them, and sends no row that is there."""
    query = select(grid_loads).where(
        grid_loads.c.kind == RUN, grid_loads.c.target_id == run_id, grid_loads.c.demand_types.is_not(None)
    )
    row = (await connection.execute(query)).one_or_none()
    if row is None:
        return None
    return RunPeriods(
        row.first_period,
        row.periods,
        Bucket(row.bucket),
        demand_types(row.demand_types) or (),
        row.by_code,
        row.history is not None,
    )


async def loaded_series(connection: AsyncConnection, run_id: UUID) -> int | None:
    """How many series the run had when it was loaded and checked; None when it is not loaded."""
    query = select(grid_loads.c.rows).where(grid_loads.c.kind == RUN, grid_loads.c.target_id == run_id)
    return (await connection.execute(query)).scalar_one_or_none()


def demand_types(stored: list[str] | None) -> tuple[DemandType, ...] | None:
    return None if stored is None else tuple(DemandType(one) for one in stored)


async def loaded_hierarchies(connection: AsyncConnection, version_ids: Collection[UUID]) -> set[UUID]:
    query = select(grid_loads.c.target_id).where(
        grid_loads.c.kind == HIERARCHY, grid_loads.c.target_id.in_(version_ids)
    )
    return set((await connection.execute(query)).scalars())


async def loaded_members(connection: AsyncConnection, version_ids: Collection[UUID]) -> dict[UUID, int]:
    """How many members each hierarchy version had when it was loaded and checked."""
    query = select(grid_loads.c.target_id, grid_loads.c.rows).where(
        grid_loads.c.kind == HIERARCHY, grid_loads.c.target_id.in_(version_ids)
    )
    return {row.target_id: row.rows for row in await connection.execute(query)}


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
    """Once per run; one loaded before its demand types were recorded gets them, and one loaded again by code is read
    there from now on."""
    types = [one.value for one in periods.demand_types]
    statement = insert(grid_loads).values(
        tenant_id=tenant_id,
        kind=RUN,
        target_id=run_id,
        rows=series,
        first_period=periods.first,
        periods=periods.periods,
        bucket=periods.bucket.value,
        demand_types=types,
        by_code=periods.by_code,
    )
    await connection.execute(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "kind", "target_id"],
            set_={"demand_types": types, "by_code": periods.by_code},
            where=or_(grid_loads.c.demand_types.is_(None), ~grid_loads.c.by_code & statement.excluded.by_code),
        )
    )


async def record_history(connection: AsyncConnection, run_id: UUID, series: int) -> None:
    """The last year of a loaded run's series is there, and counted."""
    await connection.execute(
        update(grid_loads)
        .where(grid_loads.c.kind == RUN, grid_loads.c.target_id == run_id, grid_loads.c.history.is_(None))
        .values(history=series)
    )


async def record_hierarchy(connection: AsyncConnection, tenant_id: UUID, version_id: UUID, members: int) -> None:
    """Once per version: a repeated load records nothing more."""
    statement = insert(grid_loads).values(tenant_id=tenant_id, kind=HIERARCHY, target_id=version_id, rows=members)
    await connection.execute(statement.on_conflict_do_nothing())
