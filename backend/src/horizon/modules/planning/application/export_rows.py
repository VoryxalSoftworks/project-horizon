"""The rows of a plan version's export (issue #314, 02-data-platform §7): the worker's side. One per series and period,
with the run's forecast and the plan's number, which has the edits that the export was asked with.

They come from the tables the grid reads, so a file and the grid agree. The blocks are read as the file is written, so
neither the worker nor a query holds the plan. Each takes the edits up to the last fold that the export may use from
that fold (issue #478), and only the later ones from their own rows."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Generator
from datetime import date
from functools import partial
from typing import Any
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.clickhouse import ClickHouse, Serving, TenantIdentities
from horizon.core.clickhouse_loads import KEYS, ProjectionMismatch
from horizon.core.data_scope import DataScope, use_scope
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.domain.edits import Progress
from horizon.modules.planning.domain.errors import PlanVersionNotFound
from horizon.modules.planning.domain.grid import Hierarchy, step
from horizon.modules.planning.infrastructure import adjustments_table, export_reads, grid_loads_table, versions_table
from horizon.modules.planning.infrastructure.edit_reads import Ask, Numbers, count_added

# Each block makes ClickHouse look through the whole run while its series are in no order of codes: large blocks keep
# them few, and 500,000 rows are some tens of MB.
BLOCK_ROWS = 500_000
MEASURES = ("statistical", "consensus")
HEADER = [*KEYS, "period_start", *MEASURES]


async def read_plan_rows(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
    edits_seq: int,
    scope: DataScope | None = None,
) -> tuple[list[str], Generator[pa.Table], int]:
    """The header, the blocks and how many rows they have in all, by the series' codes and the period. The plan's
    numbers have its edits up to `edits_seq`, whatever came later. The blocks are for a thread other than the event
    loop's, which reads them from ClickHouse as they are asked for; they end in a ProjectionMismatch where it does not
    hold every series that the run was loaded with. With a data scope they are the series inside it, by the hierarchies
    that the plan was made with. Raises PlanVersionNotFound."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        series = await grid_loads_table.loaded_series(connection, version.run_id)
        made_with = await versions_table.hierarchy_version_ids(connection, version_id)
    hierarchies = {Hierarchy(name): id_ for name, id_ in made_with.items()}
    if run is None or series is None:
        raise ProjectionMismatch(f"run {version.run_id}: exported before it was loaded")
    serving = Serving(clickhouse, identities)
    applied = await applied_edits(unit_of_work, partial(serving.query, context), context, version_id, edits_seq)
    numbers = Numbers(version_id, version.run_id, hierarchies, run.periods, applied, run.forecast_table)
    if scope is not None:
        with use_scope(scope):
            series = await export_reads.count_series(serving, context, numbers)
    limit = max(1, BLOCK_ROWS // run.periods)
    starts = [step(run.first, place, run.bucket) for place in range(run.periods)]
    loop = asyncio.get_running_loop()

    def blocks() -> Generator[pa.Table]:
        after, read = None, 0

        async def inside[T](asked: Coroutine[Any, Any, T]) -> T:
            with use_scope(scope):  # here, since the thread that asks has no context of the activity's
                return await asked

        def ask[T](asked: Coroutine[Any, Any, T]) -> T:
            return asyncio.run_coroutine_threadsafe(inside(asked), loop).result()

        while (last := ask(export_reads.last_of_block(serving, context, numbers, after, limit))) is not None:
            found = ask(export_reads.read_block(serving, context, numbers, after, last))
            read += found.num_rows
            after = last
            yield block_of(found, starts)
        if read != series:  # never a file that lacks some
            raise ProjectionMismatch(f"run {version.run_id}: ClickHouse holds {read} of its {series} series")

    return HEADER, blocks(), series * run.periods


async def applied_edits(
    unit_of_work: UnitOfWork, ask: Ask, context: TenantContext, version_id: UUID, edits_seq: int
) -> Progress:
    """The version's edits up to `edits_seq`, and the last fold of them that can be used."""
    async with unit_of_work.transaction(context) as connection:
        failed = (await adjustments_table.progress(connection, version_id)).failed
        folded, rows = await adjustments_table.fold_before(connection, version_id, edits_seq)
    # ClickHouse may have lost the rows of a fold: those of the edits are then read instead.
    if folded and await count_added(ask, "plan_folds", version_id, folded) != rows:
        folded = 0
    return Progress(edits_seq, tuple(seq for seq in failed if seq <= edits_seq), folded=folded)


def block_of(found: pa.Table, starts: list[date]) -> pa.Table:
    """A row per series and period, from one per series with its periods in arrays. A code that the series does not have
    is null."""
    count, periods = found.num_rows, len(starts)
    each = pc.list_parent_indices(found.column(MEASURES[0]).combine_chunks())  # not numpy: the API imports this module
    columns: dict[str, pa.Array[pa.Scalar[pa.DataType]]] = {}
    for key in KEYS:
        codes = found.column(key).cast(pa.string()).combine_chunks()
        known = pc.if_else(pc.equal(codes, pa.scalar("")), pa.scalar(None, pa.string()), codes)
        columns[key] = pc.take(known, each)
    columns["period_start"] = pa.array(starts * count, pa.date32())
    for measure in MEASURES:
        values = found.column(measure).combine_chunks()
        if pc.any(pc.not_equal(pc.list_value_length(values), pa.scalar(periods))).as_py():
            raise ProjectionMismatch("ClickHouse holds a series with other periods than its run's")
        columns[measure] = pc.list_flatten(values).cast(pa.float64())
    return pa.table(columns)
