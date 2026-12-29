"""Which edits, locks and comments of a plan are inside the caller's data scope (issue #562): those that name only
nodes under the scope's, by the hierarchy versions that the plan was made with. PostgreSQL decides, before anything is
read of the serving store or saved. The numbers have the scope as conditions of their queries instead
(`horizon.core.data_scope`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.data_scope import current_scope
from horizon.core.http.data_scope import OutsideDataScope
from horizon.modules.planning.application.overlaps import lines_above
from horizon.modules.planning.domain.edits import Edit
from horizon.modules.planning.domain.grid import Filter, Hierarchy
from horizon.modules.planning.domain.scopes import covers
from horizon.modules.planning.infrastructure import versions_table


async def check_inside(
    connection: AsyncConnection, hierarchies: Mapping[Hierarchy, UUID], filters: Sequence[Filter]
) -> None:
    """Raises OutsideDataScope unless all that passes these filters is inside: an edit that is partly outside is
    refused, and never cut down to the part inside."""
    scope = current_scope()
    if scope is None:
        return
    if not covers(scope, filters, await lines_above(connection, hierarchies, [filters])):
        raise OutsideDataScope("this names more than your data scope: choose nodes inside it")


async def only_inside[T](
    connection: AsyncConnection,
    hierarchies: Mapping[Hierarchy, UUID],
    found: Sequence[T],
    filters_of: Callable[[T], Sequence[Filter]],
) -> list[T]:
    """Those of `found` that are wholly inside: what is written about more may quote numbers of the rest."""
    scope = current_scope()
    if scope is None or not found:
        return list(found)
    lines = await lines_above(connection, hierarchies, [filters_of(one) for one in found])
    return [one for one in found if covers(scope, filters_of(one), lines)]


async def edits_inside(
    connection: AsyncConnection, hierarchies: Mapping[Hierarchy, UUID], edits: Sequence[Edit]
) -> list[Edit]:
    return await only_inside(connection, hierarchies, edits, lambda edit: edit.change.scope)


async def hierarchies_of(connection: AsyncConnection, version_id: UUID) -> dict[Hierarchy, UUID]:
    """The hierarchy versions that a plan was made with; nothing is asked for a caller without a scope."""
    if current_scope() is None:
        return {}
    made_with = await versions_table.hierarchy_version_ids(connection, version_id)
    return {Hierarchy(name): id_ for name, id_ in made_with.items()}
