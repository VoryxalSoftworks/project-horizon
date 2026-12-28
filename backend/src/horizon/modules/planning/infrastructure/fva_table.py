"""`planning.plan_accuracy` and `planning.fva_results` (migration 6f2b9d4e8a13): what frozen plans were compared with,
and what was found. Every function runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    SmallInteger,
    Table,
    Text,
    Uuid,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.planning.domain.fva import Counted, Key, LevelResult, Measured
from horizon.modules.planning.domain.grid import Hierarchy, Level
from horizon.modules.planning.domain.versions import PlanStatus
from horizon.modules.planning.infrastructure import grid_loads_table
from horizon.modules.planning.infrastructure.grid_loads_table import RunPeriods
from horizon.modules.planning.infrastructure.versions_table import plan_versions

_metadata = MetaData(schema="planning")
plan_accuracy = Table(
    "plan_accuracy",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("snapshot_version", Integer, nullable=False),
    Column("first_period", Date, nullable=False),
    Column("periods", Integer, nullable=False),
    Column("measured_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
fva_results = Table(
    "fva_results",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("plan_version_id", Uuid, primary_key=True),
    Column("demand_type", Text, primary_key=True),
    Column("hierarchy", Text, primary_key=True),
    Column("level", SmallInteger, primary_key=True),
    Column("adjuster", Text, primary_key=True),
    Column("sold", ARRAY(Float)),
    Column("forecast_error", ARRAY(Float)),
    Column("plan_error", ARRAY(Float)),
    Column("compared", ARRAY(BigInteger)),
    Column("missing", ARRAY(BigInteger)),
    Column("censored", ARRAY(BigInteger)),
    Column("gained", ARRAY(Float)),
    Column("measured_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
_KEYS = ("tenant_id", "plan_version_id", "demand_type", "hierarchy", "level", "adjuster")
_NUMBERS = ("sold", "forecast_error", "plan_error", "compared", "missing", "censored", "gained")
ROWS_AT_ONCE = 500  # of an insert: PostgreSQL takes 32,767 parameters


@dataclass(frozen=True, slots=True)
class FrozenPlan:
    id: UUID
    run_id: UUID
    run: RunPeriods
    series: int  # the run's
    measured: Measured | None


async def frozen_since(connection: AsyncConnection, since: datetime) -> list[UUID]:
    """The tenant's frozen plans whose first period began after `since`, those first that were never measured, then
    those measured the longest ago."""
    query = (
        select(plan_versions.c.id)
        .outerjoin(
            plan_accuracy,
            (plan_accuracy.c.tenant_id == plan_versions.c.tenant_id)
            & (plan_accuracy.c.plan_version_id == plan_versions.c.id),
        )
        .where(plan_versions.c.status == PlanStatus.FROZEN.value, plan_versions.c.freezes_at > since)
        .order_by(plan_accuracy.c.measured_at.asc().nulls_first(), plan_versions.c.id)
    )
    return list((await connection.execute(query)).scalars())


async def get_frozen(connection: AsyncConnection, plan_version_id: UUID) -> FrozenPlan | None:
    """A frozen plan with its last comparison; None when it, or what is loaded of its run, is not there."""
    query = select(plan_versions.c.run_id).where(
        plan_versions.c.id == plan_version_id, plan_versions.c.status == PlanStatus.FROZEN.value
    )
    run_id = (await connection.execute(query)).scalar_one_or_none()
    run = None if run_id is None else await grid_loads_table.get_run_periods(connection, run_id)
    series = None if run_id is None else await grid_loads_table.loaded_series(connection, run_id)
    if run_id is None or run is None or series is None:
        return None
    return FrozenPlan(plan_version_id, run_id, run, series, await get_measured(connection, plan_version_id))


async def get_measured(connection: AsyncConnection, plan_version_id: UUID) -> Measured | None:
    query = select(plan_accuracy).where(plan_accuracy.c.plan_version_id == plan_version_id)
    row = (await connection.execute(query)).one_or_none()
    if row is None:
        return None
    return Measured(row.plan_version_id, row.snapshot_version, row.first_period, row.periods, row.measured_at)


async def record_results(
    connection: AsyncConnection,
    tenant_id: UUID,
    measured: Measured,
    adjusters: Sequence[str],
    results: Mapping[Key, LevelResult],
) -> bool:
    """Put this comparison in the place of an earlier one, all of it: whether it did. One with a newer version of the
    demand history stays. A frozen plan has the same levels and adjusters each time, so every row is written again."""
    values = {
        "snapshot_version": measured.snapshot_version,
        "first_period": measured.first_period,
        "periods": measured.periods,
        "measured_at": measured.measured_at,
    }
    head = insert(plan_accuracy).values(tenant_id=tenant_id, plan_version_id=measured.plan_version_id, **values)
    written = await connection.execute(  # and holds the row: of two at once, one waits for the other
        head.on_conflict_do_update(
            index_elements=["tenant_id", "plan_version_id"],
            set_=values,
            where=plan_accuracy.c.snapshot_version <= measured.snapshot_version,
        )
    )
    if not written.rowcount:
        return False
    rows = []
    for key, found in results.items():
        of_level = {
            "tenant_id": tenant_id,
            "plan_version_id": measured.plan_version_id,
            "demand_type": key.demand_type.value if key.demand_type else "",
            "hierarchy": key.level.hierarchy.value if key.level else "",
            "level": key.level.level if key.level else 0,
            "measured_at": measured.measured_at,
        }
        itself = {
            "sold": found.sold,
            "forecast_error": found.forecast_error,
            "plan_error": found.plan_error,
            "compared": found.counted.compared,
            "missing": found.counted.missing,
            "censored": found.counted.censored,
        }
        rows.append({**of_level, "adjuster": "", **itself, "gained": None})
        rows += [
            {**of_level, "adjuster": who, **dict.fromkeys(itself), "gained": gained}
            for who, gained in zip(adjusters, found.gained, strict=True)
        ]
    for place in range(0, len(rows), ROWS_AT_ONCE):
        statement = insert(fva_results).values(rows[place : place + ROWS_AT_ONCE])
        again = {name: statement.excluded[name] for name in (*_NUMBERS, "measured_at")}
        await connection.execute(statement.on_conflict_do_update(index_elements=_KEYS, set_=again))
    return True


async def read_result(
    connection: AsyncConnection, plan_version_id: UUID, key: Key
) -> tuple[LevelResult, tuple[str, ...]] | None:
    """The result at one level, and its adjusters, in the order of `gained`."""
    query = select(fva_results).where(
        fva_results.c.plan_version_id == plan_version_id,
        fva_results.c.demand_type == (key.demand_type.value if key.demand_type else ""),
        fva_results.c.hierarchy == (key.level.hierarchy.value if key.level else ""),
        fva_results.c.level == (key.level.level if key.level else 0),
    )
    rows = (await connection.execute(query.order_by(fva_results.c.adjuster))).all()
    if not rows:
        return None
    itself, others = rows[0], rows[1:]  # '' comes first
    counted = Counted(tuple(itself.compared), tuple(itself.missing), tuple(itself.censored))
    errors = (tuple(itself.sold), tuple(itself.forecast_error), tuple(itself.plan_error))
    result = LevelResult(*errors, tuple(tuple(row.gained) for row in others), counted)
    return result, tuple(row.adjuster for row in others)


def levels_of(counts: Mapping[str, int]) -> list[Level | None]:
    """Each series on its own, and every level of every hierarchy. A hierarchy that the plan was made without has its
    members only."""
    return [None, *(Level(one, level) for one in Hierarchy for level in range(1, max(1, counts.get(one, 1)) + 1))]
