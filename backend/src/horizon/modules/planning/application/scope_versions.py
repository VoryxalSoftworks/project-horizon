"""The hierarchy versions that a data scope is read by where there is no plan with its own: the newest ones, once the
serving store has them (issue #562)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from horizon.core.data_scope import DataScope, Dimension
from horizon.core.http.data_scope import DataScopeNotReady
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog.api import read_latest_hierarchy_versions_in
from horizon.modules.planning.infrastructure import grid_loads_table

# Starts the load of a hierarchy version, unless it runs.
StartHierarchyLoad = Callable[[TenantContext, UUID], Awaitable[None]]


async def find_scope_versions(
    unit_of_work: UnitOfWork, context: TenantContext, scope: DataScope, start: StartHierarchyLoad
) -> dict[Dimension, UUID]:
    """The newest version of each hierarchy that the scope names by its nodes; a hierarchy that has none is left out,
    and the scope then matches nothing. Raises DataScopeNotReady, having asked for the load, while one is not in the
    serving store: an older version would show what the newest one took out of the scope."""
    async with unit_of_work.transaction(context) as connection:
        newest = await read_latest_hierarchy_versions_in(connection)
        needed = {one: newest[one.value][0] for one in scope.above_members if one.value in newest}
        missing = set(needed.values()) - await grid_loads_table.loaded_hierarchies(connection, needed.values())
    for version_id in sorted(missing):
        await start(context, version_id)
    if missing:
        raise DataScopeNotReady("the newest hierarchies are being loaded; ask again", retry_after=2)
    return needed
