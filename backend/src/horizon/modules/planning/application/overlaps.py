"""Which events of a plan version's log meet an edit (ADR-0018, 05-planning-engine §5.3), from the log and the
hierarchies alone: for the API, which refuses a stale edit, and for the worker, which looks for the locks an edit has to
leave alone (issue #506)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.catalog.api import read_hierarchy_lines_in
from horizon.modules.planning.domain.edits import Change, Edit, Lines, Span, overlap
from horizon.modules.planning.domain.grid import OUTSIDE, Filter, Hierarchy, step
from horizon.modules.planning.domain.locks import Locks
from horizon.modules.planning.infrastructure import adjustments_table
from horizon.modules.planning.infrastructure.grid_loads_table import RunPeriods
from horizon.modules.planning.infrastructure.lock_reads import Held


async def overlapping(
    connection: AsyncConnection, version_id: UUID, hierarchies: Mapping[Hierarchy, UUID], change: Change, *, after: int
) -> list[Edit]:
    """The events after `after` whose scope and periods meet the edit's, in order."""
    edits = await adjustments_table.edits_after(connection, version_id, after, change.first, change.last)
    return await _meeting(connection, hierarchies, change, edits)


async def locks_around(
    connection: AsyncConnection,
    version_id: UUID,
    hierarchies: Mapping[Hierarchy, UUID],
    change: Change,
    run: RunPeriods,
    places: Span,
    *,
    up_to: int,
) -> Held | None:
    """The locks that the edit has to leave alone: those in force after the event `up_to`. None when none meets it, and
    then the edit is worked out as if there were no locks at all."""
    met = await locks_near(connection, version_id, hierarchies, change, up_to=up_to)
    if not met:
        return None
    found = Locks.of([lock.change for lock in met])
    starts = (step(run.first, places.skipped + place, run.bucket) for place in range(places.length))
    return Held(found, tuple(found.at(start) for start in starts))


async def locks_near(
    connection: AsyncConnection,
    version_id: UUID,
    hierarchies: Mapping[Hierarchy, UUID],
    change: Change,
    *,
    up_to: int | None,
) -> list[Edit]:
    """The locks in force after the event `up_to`, or now, whose scope and periods meet the change's, in order: all
    that hold a cell of it, and maybe some that have no series there."""
    locks = await adjustments_table.locks_in_force(connection, version_id, up_to, change.first, change.last)
    return await _meeting(connection, hierarchies, change, locks)


async def _meeting(
    connection: AsyncConnection, hierarchies: Mapping[Hierarchy, UUID], change: Change, edits: Sequence[Edit]
) -> list[Edit]:
    if not edits:
        return []
    lines = await lines_above(connection, hierarchies, [change.scope, *(edit.change.scope for edit in edits)])
    return [edit for edit in edits if overlap(change, edit.change, lines)]


async def lines_above(
    connection: AsyncConnection, hierarchies: Mapping[Hierarchy, UUID], scopes: Sequence[Sequence[Filter]]
) -> dict[Hierarchy, Lines]:
    """The nodes above every code that these scopes name."""
    found = {hierarchy: Lines({}, {}) for hierarchy in Hierarchy}
    for hierarchy, version_id in hierarchies.items():
        members, nodes = set[str](), set[str]()
        for one in (one for scope in scopes for one in scope if one.at.hierarchy is hierarchy):
            (members if one.at.level == 1 else nodes).update(one.codes)
        nodes.discard(OUTSIDE)
        if members or nodes:
            found[hierarchy] = Lines(*await read_hierarchy_lines_in(connection, version_id, members, nodes))
    return found
