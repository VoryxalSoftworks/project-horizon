"""The planning grid (issue #414, 05-planning-engine §2, 09-api-design §4): a plan version's numbers at any level of its
hierarchies. Before a plan has edits of its own (#31), its numbers are the point forecast of the run it is built on.

ClickHouse sums, PostgreSQL knows what the plan version is made of, what is loaded and the names. A plan version whose
run or hierarchy versions are not loaded yet has its load started, and the caller asks again."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.clickhouse import Serving
from horizon.core.http.pagination import PageParams, decode_cursor, encode_cursor, query_digest
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog.api import (
    read_hierarchy_level_counts_in,
    read_member_names_in,
    read_node_names_in,
)
from horizon.modules.planning.domain.errors import GridLoadFailed, GridNotReady, PlanVersionNotFound
from horizon.modules.planning.domain.grid import OUTSIDE, GridPage, GridQuery, GridRow, Hierarchy, Level, columns
from horizon.modules.planning.infrastructure import grid_loads_table, grid_reads, versions_table

ASK_AGAIN_SECONDS = 3
FAILED_FOR = timedelta(minutes=15)  # a load that failed for good is not started again before

StartLoad = Callable[[TenantContext, UUID], Awaitable[None]]


async def query_grid(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    version_id: UUID,
    query: GridQuery,
    page: PageParams,
    *,
    start_load: StartLoad,
) -> GridPage:
    """One page of rows, by code. Raises PlanVersionNotFound, InvalidGridQuery, InvalidCursor, GridNotReady or
    GridLoadFailed."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        made_with = await versions_table.hierarchy_version_ids(connection, version_id)
        versions = {Hierarchy(name): id_ for name, id_ in made_with.items()}
        counts = await read_hierarchy_level_counts_in(connection, versions.values())
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        loaded = await grid_loads_table.loaded_hierarchies(connection, versions.values())
        since_failure = await grid_loads_table.since_failure(connection, version_id)
    query.check_levels({name: counts[id_] for name, id_ in versions.items()})
    if run is None or loaded != set(versions.values()):
        if since_failure is not None and since_failure < FAILED_FOR:
            seconds = int((FAILED_FOR - since_failure).total_seconds())
            raise GridLoadFailed("the plan version could not be loaded for the grid", retry_after=seconds)
        await start_load(context, version_id)
        raise GridNotReady("the plan version is being loaded for the grid", retry_after=ASK_AGAIN_SECONDS)
    shown = columns(query, run.first, run.periods, run.bucket)
    digest = query_digest("planning.grid", str(version_id), repr(query))
    after = None if page.cursor is None else str(decode_cursor(page.cursor, digest, [str])[0])
    found = await grid_reads.read_rows(serving, context, query, version.run_id, versions, after, page.limit + 1, shown)
    more, found = len(found) > page.limit, found[: page.limit]
    async with unit_of_work.transaction(context) as connection:
        names = await _names(connection, query.shown, versions, [row.code for row in found if row.code != OUTSIDE])
    rows = tuple(GridRow(row.code, names.get(row.code), row.series, tuple(shown.of(row.values))) for row in found)
    return GridPage(shown.starts, rows, encode_cursor(digest, [found[-1].code]) if more else None)


async def _names(
    connection: AsyncConnection, shown: Level, versions: dict[Hierarchy, UUID], codes: list[str]
) -> dict[str, str]:
    if shown.level == 1:
        return await read_member_names_in(connection, shown.hierarchy.value, codes)
    return await read_node_names_in(connection, versions[shown.hierarchy], codes)
