"""Apply a plan version's edits, one after the other (issue #431, ADR-0025): the worker's side. What an edit adds
depends only on the forecast and on the edits before it, so a repeat finds the same, and its rows are one insert of one
block, there whole or not at all."""

from __future__ import annotations

import io
import logging
from collections.abc import Callable
from functools import partial
from uuid import UUID

import pyarrow.parquet as pq

from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, Serving, TenantIdentities
from horizon.core.clickhouse_loads import COLUMNS, TENANT, ProjectionMismatch
from horizon.core.errors import HorizonError
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.domain.edits import Edit, EditStatus, Progress, effect, span
from horizon.modules.planning.domain.errors import PlanVersionNotFound
from horizon.modules.planning.domain.grid import Hierarchy
from horizon.modules.planning.infrastructure import adjustments_table, edit_reads, grid_loads_table, versions_table
from horizon.modules.planning.infrastructure.edit_reads import Numbers

logger = logging.getLogger(__name__)

NOT_APPLIED = "not_applied"  # a fault of the service, whose reason is in the logs
_ROWS = ", ".join(f"{name} String" for name in COLUMNS.split(", "))


async def apply_edits(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
    up_to: int,
    *,
    beat: Callable[[], None] = lambda: None,
) -> None:
    """Every pending edit up to `up_to`, in order. One that cannot be applied ends as `failed`, changes nothing, and
    the next ones follow. Raises a ClickHouseError that asking again may not get."""
    while True:
        async with unit_of_work.transaction(context) as connection:
            edit = await adjustments_table.next_pending(connection, version_id, up_to)
        if edit is None:
            return
        try:
            series, delta = await _apply(unit_of_work, clickhouse, identities, context, edit)
        except (ClickHouseError, HorizonError) as error:
            if isinstance(error, ClickHouseError) and error.code in RETRYABLE:
                raise
            refused = isinstance(error, HorizonError) and error.status == 422  # by the edits before it
            code = str(error.code) if refused else NOT_APPLIED
            if not refused:
                extra = {"plan_version_id": str(version_id), "seq": edit.seq}
                logger.error("an edit was not applied", extra=extra, exc_info=error)
            async with unit_of_work.transaction(context) as connection:
                await adjustments_table.end_edit(connection, edit.id, EditStatus.FAILED, error_code=code)
        else:
            async with unit_of_work.transaction(context) as connection:
                await adjustments_table.end_edit(connection, edit.id, EditStatus.APPLIED, series=series, delta=delta)
        beat()


async def _apply(
    unit_of_work: UnitOfWork, clickhouse: ClickHouse, identities: TenantIdentities, context: TenantContext, edit: Edit
) -> tuple[int, float]:
    """The series the edit changed, and what it added in all."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, edit.plan_version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        made_with = await versions_table.hierarchy_version_ids(connection, version.id)
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        failed = (await adjustments_table.progress(connection, version.id)).failed
    if run is None:
        raise ProjectionMismatch(f"run {version.run_id}: edited before it was loaded")
    hierarchies = {Hierarchy(name): id_ for name, id_ in made_with.items()}
    before = Progress(edit.seq - 1, tuple(seq for seq in failed if seq < edit.seq))
    numbers = Numbers(version.id, version.run_id, hierarchies, run.periods, before)
    places = span(edit.change.first, edit.change.last, run.first, run.periods, run.bucket)
    ask = partial(Serving(clickhouse, identities).query, context)
    found = effect(edit.change, await edit_reads.read_totals(ask, numbers, edit.change, places))
    if not await edit_reads.count_added(ask, version.id, edit.seq):
        sql, params = edit_reads.added_rows(numbers, edit.change, places, found)
        rows = await clickhouse.parquet(await identities.reader(context.tenant_id), sql, params)
        block = pq.read_metadata(io.BytesIO(rows)).num_rows + 1
        await clickhouse.insert(
            await identities.batch(context.tenant_id),
            f"INSERT INTO plan_edits (tenant_id, plan_version_id, seq, series_id, {COLUMNS}, added) "  # noqa: S608
            f"SELECT {TENANT}, {{version:UUID}}, {{seq:UInt32}}, series_id, {COLUMNS}, added "
            f"FROM input('series_id UInt64, {_ROWS}, added Array(Float64)') FORMAT Parquet",
            memoryview(rows),
            {"version": version.id, "seq": edit.seq},
            {
                "insert_deduplication_token": f"{context.tenant_id}:{version.id}:{edit.seq}",
                "max_insert_threads": 1,
                "max_insert_block_size": block,
                "min_insert_block_size_rows": block,
                "min_insert_block_size_bytes": 0,
            },
        )
    if await edit_reads.count_added(ask, version.id, edit.seq) != found.changed:
        raise ProjectionMismatch(f"plan version {version.id}, edit {edit.seq}: ClickHouse does not hold its rows")
    return found.changed, found.after - found.before
