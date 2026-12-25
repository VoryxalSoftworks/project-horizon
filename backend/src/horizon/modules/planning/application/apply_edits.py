"""Apply a plan version's edits, one after the other (issues #431 and #31, ADR-0025): the worker's side. What an edit
adds depends only on the forecast and on the edits before it, so a repeat finds the same, and its rows are one insert of
one block, there whole or not at all. For the same reason the log gives back what the serving store loses
(`replay_edits`)."""

from __future__ import annotations

import io
import logging
from collections.abc import Callable, Mapping
from functools import partial
from uuid import UUID, uuid4

import pyarrow.parquet as pq

from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, Serving, TenantIdentities, Value
from horizon.core.clickhouse_loads import COLUMNS, TENANT, ProjectionMismatch
from horizon.core.errors import HorizonError
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.domain.edits import Edit, EditStatus, Progress, check_periods, effect, needs_fold, span
from horizon.modules.planning.domain.errors import DemandTypeRequired, PlanVersionNotFound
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
    the next ones follow. Folds them as soon as there are many, so that an edit is never read over the rows of many
    others that wait with it. Raises a ClickHouseError that asking again may not get."""
    folds = True
    while True:
        async with unit_of_work.transaction(context) as connection:
            edit = await adjustments_table.next_pending(connection, version_id, up_to)
        if edit is None:
            break
        if folds:
            folds = await _try_fold(unit_of_work, clickhouse, identities, context, version_id)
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
    await _fold(unit_of_work, clickhouse, identities, context, version_id)


async def replay_edits(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
    *,
    beat: Callable[[], None] = lambda: None,
) -> None:
    """Put back, from the log, whatever the serving store lost of the version's edits (ADR-0009): the rows of each
    applied edit, in order, and those of its last fold. What is there stays, and an edit that failed adds nothing again.
    One at a time for a version, whose edits must not be applied meanwhile: they would be worked out from what is
    there. Raises a ProjectionMismatch when an edit does not change as many series as it did."""
    again = f":{uuid4()}"  # ClickHouse remembers the inserts whose rows it lost, and would take these for repeats
    async with unit_of_work.transaction(context) as connection:
        edits = await adjustments_table.applied_edits(connection, version_id)
        done = await adjustments_table.progress(connection, version_id)
    for edit in edits:
        series, _ = await _apply(unit_of_work, clickhouse, identities, context, edit, again=again)
        if series != edit.series:
            raise ProjectionMismatch(f"plan version {version_id}, edit {edit.seq}: replayed on other series")
        beat()
    if done.folded:
        failed = tuple(seq for seq in done.failed if seq <= done.folded)
        await _add_up(clickhouse, identities, context, version_id, Progress(done.folded, failed), again)


async def _apply(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    edit: Edit,
    *,
    again: str = "",
) -> tuple[int, float]:
    """The series the edit changed, and what it added in all. With `again`, a
    replay, from the rows of the edits alone: those of a fold may be lost."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, edit.plan_version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        made_with = await versions_table.hierarchy_version_ids(connection, version.id)
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
        done = await adjustments_table.progress(connection, version.id)
        largest = await adjustments_table.largest_before(connection, version.id, edit.seq)
        made_in = None  # the run that a carried edit was made for
        if edit.carried_from is not None and version.based_on is not None:
            earlier = await versions_table.get_version(connection, version.based_on)
            if earlier is not None:
                made_in = await grid_loads_table.get_run_periods(connection, earlier.run_id)
        undone = None
        if edit.undoes is not None:
            undone = await adjustments_table.get_edit(connection, version.id, seq=edit.undoes)
    if run is None:
        raise ProjectionMismatch(f"run {version.run_id}: edited before it was loaded")
    if undone is not None:  # nothing that later edits changed is in it, so its rows are what there is to take away
        rows = edit_reads.undone_rows(version.id, undone.seq)
        await _keep(
            clickhouse, identities, context, "plan_edits", version.id, edit.seq, rows, undone.series or 0, again
        )
        return undone.series or 0, edit.change.value
    hierarchies = {Hierarchy(name): id_ for name, id_ in made_with.items()}
    failed = tuple(seq for seq in done.failed if seq < edit.seq)
    folded = done.folded if not again and done.folded < edit.seq else 0
    before = Progress(edit.seq - 1, failed, folded=folded, largest=largest)
    numbers = Numbers(version.id, version.run_id, hierarchies, run.periods, before, run.forecast_table)
    if edit.carried_from is not None:
        if made_in is None:
            raise ProjectionMismatch(
                f"plan version {version.id}, edit {edit.seq}: the run it was made for is not loaded"
            )
        if edit.change.demand_type is None and len(run.demand_types) > 1:
            raise DemandTypeRequired("the run has series of several demand types, and the edit names none")
        check_periods(edit.change, made_in.bucket, run.first, run.periods, run.bucket)
    places = span(edit.change.first, edit.change.last, run.first, run.periods, run.bucket)
    ask = partial(Serving(clickhouse, identities).query, context)
    found = effect(edit.change, await edit_reads.read_totals(ask, numbers, edit.change, places))
    rows = edit_reads.added_rows(numbers, edit.change, places, found)
    await _keep(clickhouse, identities, context, "plan_edits", version.id, edit.seq, rows, found.changed, again)
    return found.changed, found.after - found.before


async def _try_fold(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
) -> bool:
    """`_fold` before the next edit, which does not wait for one that is refused: whether to try it for later ones."""
    try:
        return await _fold(unit_of_work, clickhouse, identities, context, version_id)
    except ClickHouseError as error:
        logger.warning("edits were not folded yet", extra={"plan_version_id": str(version_id)}, exc_info=error)
        return False


async def _fold(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
) -> bool:
    """Add up the version's edits that have ended, one row per series, when many rows came since the last time. Reads
    are only slower without it, so a fault of it is no fault of the edits, and the answer is False. Raises a
    ClickHouseError that asking again may not get."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        done = await adjustments_table.progress(connection, version_id)
        rows = await adjustments_table.rows_to_fold(connection, version_id, done)
        series = None if version is None else await grid_loads_table.loaded_series(connection, version.run_id)
    if series is None or not needs_fold(rows, series):
        return True
    try:
        folded = await _add_up(clickhouse, identities, context, version_id, done)
    except (ClickHouseError, HorizonError) as error:
        if isinstance(error, ClickHouseError) and error.code in RETRYABLE:
            raise
        logger.error("edits were not folded", extra={"plan_version_id": str(version_id)}, exc_info=error)
        return False
    async with unit_of_work.transaction(context) as connection:
        await adjustments_table.record_fold(connection, context.tenant_id, version_id, done.seq, folded)
    return True


async def _add_up(
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
    done: Progress,
    again: str = "",
) -> int:
    """The fold of the edits up to `done`, in the serving store; how many series it has."""
    sql, params = edit_reads.folded_rows(version_id, done)
    series = await edit_reads.count_of(partial(Serving(clickhouse, identities).query, context), sql, params)
    await _keep(clickhouse, identities, context, "plan_folds", version_id, done.seq, (sql, params), series, again)
    return series


async def _keep(
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    table: str,
    version_id: UUID,
    seq: int,
    rows: tuple[str, Mapping[str, Value]],
    expected: int,
    again: str,
) -> None:
    """Insert the rows of a query, unless they are there, and count them. Raises ProjectionMismatch."""
    ask = partial(Serving(clickhouse, identities).query, context)
    if not await edit_reads.count_added(ask, table, version_id, seq):
        found = await clickhouse.parquet(await identities.reader(context.tenant_id), *rows)
        block = pq.read_metadata(io.BytesIO(found)).num_rows + 1
        await clickhouse.insert(
            await identities.batch(context.tenant_id),
            f"INSERT INTO {clickhouse.target(table)} (tenant_id, plan_version_id, seq, series_id, {COLUMNS}, added) "  # noqa: S608
            f"SELECT {TENANT}, {{version:UUID}}, {{seq:UInt32}}, series_id, {COLUMNS}, added "
            f"FROM input('series_id UInt64, {_ROWS}, added Array(Float64)') FORMAT Parquet",
            memoryview(found),
            {"version": version_id, "seq": seq},
            {
                "insert_deduplication_token": f"{context.tenant_id}:{version_id}:{seq}{again}",
                "max_insert_threads": 1,
                "max_insert_block_size": block,
                "min_insert_block_size_rows": block,
                "min_insert_block_size_bytes": 0,
            },
        )
    if await edit_reads.count_added(ask, table, version_id, seq) != expected:
        raise ProjectionMismatch(f"plan version {version_id}, edit {seq}: ClickHouse does not hold its rows")
