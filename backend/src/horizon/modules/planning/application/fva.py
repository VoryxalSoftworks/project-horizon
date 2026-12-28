"""The forecast value added of a frozen plan (issue #32, 05-planning-engine §6): what the API reads of it. The worker
works it out (`fva_measure`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog.api import read_hierarchy_level_counts_in
from horizon.modules.planning.domain.demand_types import DemandType, demand_type_of
from horizon.modules.planning.domain.errors import InvalidGridQuery, PlanVersionNotFound
from horizon.modules.planning.domain.fva import Key, LevelResult, Measured, is_final, settles_at
from horizon.modules.planning.domain.grid import Level, step
from horizon.modules.planning.domain.versions import PlanVersion
from horizon.modules.planning.infrastructure import fva_table, grid_loads_table, versions_table
from horizon.modules.tenancy import api as tenancy

# The demand snapshot that a run was made from. The forecasting module has it, and its `api.py` needs the `ml` group,
# which the API's image does not have, so the worker passes it in.
SnapshotOfRun = Callable[[UnitOfWork, TenantContext, UUID], Awaitable[UUID]]


@dataclass(frozen=True, slots=True)
class Gained:
    """What the edits of an adjuster took from the error, by period."""

    user_id: str | None  # None: of all those that the caller may not tell apart
    by_period: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class Fva:
    version: PlanVersion
    demand_type: DemandType | None
    measured: Measured | None  # None: not compared yet
    final: bool
    starts: tuple[date, ...]  # of the periods that count
    result: LevelResult | None
    gained: tuple[Gained, ...]
    people: Mapping[str, tenancy.Member]


async def read_fva(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    level: Level | None,
    demand_type: DemandType | None,
    *,
    reader: str | None,
    sees_all: bool,
    now: datetime,
) -> Fva:
    """The errors of a plan at one level, or of each series on its own. With `sees_all`, by each adjuster; without it,
    `reader` gets their own part and the others' as one. Raises PlanVersionNotFound, DemandTypeRequired, or
    InvalidGridQuery for a level or a type that the plan does not have."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        if level is not None:
            made_with = await versions_table.hierarchy_version_ids(connection, version_id)
            counts = await read_hierarchy_level_counts_in(connection, made_with.values())
            of_hierarchy = made_with.get(level.hierarchy)
            if level.level > max(1, 1 if of_hierarchy is None else counts.get(of_hierarchy, 1)):
                raise InvalidGridQuery(f"the plan's {level.hierarchy.value} hierarchy has no level {level.level}")
        demand_type = demand_type_of(version.demand_types or (), demand_type)
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        measured = await fva_table.get_measured(connection, version_id)
        found = None
        if measured is not None:
            found = await fva_table.read_result(connection, version_id, Key(demand_type, level))
        if measured is None or run is None or found is None:
            return Fva(version, demand_type, None, False, (), None, (), {})
        result, adjusters = found
        gained = _shown(dict(zip(adjusters, result.gained, strict=True)), reader, sees_all)
        people = await tenancy.read_colleagues(connection, [one.user_id for one in gained if one.user_id is not None])
    starts = tuple(step(measured.first_period, place, run.bucket) for place in range(measured.periods))
    final = is_final(settles_at(run.first, run.periods, run.bucket), measured.measured_at, now)
    return Fva(version, demand_type, measured, final, starts, result, gained, people)


def _shown(gained: Mapping[str, tuple[float, ...]], reader: str | None, sees_all: bool) -> tuple[Gained, ...]:
    if sees_all:
        return tuple(Gained(who, values) for who, values in gained.items())
    own = tuple(Gained(who, values) for who, values in gained.items() if who == reader)
    others = [values for who, values in gained.items() if who != reader]
    if not others:
        return own
    return (*own, Gained(None, tuple(map(sum, zip(*others, strict=True)))))
