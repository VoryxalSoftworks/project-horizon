"""Apply a plan version's edits, one after the other (issues #431 and #31, ADR-0025): the worker's side. What an edit
adds depends only on the forecast and on the edits before it, so a repeat finds the same. For the same reason the log
gives back what the serving store loses (`replay_edits`).

The rows of an edit, and of a fold, are worked out and written a slice of the series at a time (issue #477), each one
insert of one block, there whole or not at all. The whole is there when PostgreSQL says so, which is after the rows of
every slice are counted: no read takes them before. A repeat adds the slices that are missing.

An edit obeys the locks that are in force at its place in the log (issue #506), also when it is applied again: a lock
or an unlock that came after it changes nothing of it. Those two have no rows of their own."""

from __future__ import annotations

import io
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from uuid import UUID, uuid4

import pyarrow.parquet as pq

from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, Serving, TenantIdentities, Value
from horizon.core.clickhouse_loads import COLUMNS, TENANT, ProjectionMismatch
from horizon.core.errors import HorizonError
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.application.overlaps import locks_around
from horizon.modules.planning.domain.edits import (
    Edit,
    EditStatus,
    Effect,
    Operation,
    Progress,
    Totals,
    check_periods,
    effect,
    needs_fold,
    span,
    tolerance,
)
from horizon.modules.planning.domain.errors import (
    DemandTypeRequired,
    GridNotReady,
    LocksExceedTotal,
    NothingToSpread,
    PlanVersionNotFound,
    ScopeLocked,
)
from horizon.modules.planning.domain.grid import Hierarchy
from horizon.modules.planning.infrastructure import adjustments_table, edit_reads, grid_loads_table, versions_table
from horizon.modules.planning.infrastructure.edit_reads import Numbers, Slice

type Rows = Callable[[Slice], tuple[str, Mapping[str, Value]]]  # the query for those of a slice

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
    history_later: bool = False,
    beat: Callable[[], None] = lambda: None,
) -> None:
    """Every pending edit up to `up_to`, in order. One that cannot be applied ends as `failed`, changes nothing, and
    the next ones follow. With `history_later`, one that needs a history which is not loaded is no failure: it raises
    GridNotReady, and waits with those after it. Folds the edits as soon as there are many, so that one is never read
    over the rows of many others that wait with it. Raises a ClickHouseError that asking again may not get."""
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
            if history_later and isinstance(error, GridNotReady):
                raise
            by_locks = isinstance(error, ScopeLocked | LocksExceedTotal)
            refused = by_locks or (isinstance(error, HorizonError) and error.status == 422)  # by the edits before it
            code = str(error.code) if refused else NOT_APPLIED
            if not refused:
                extra = {"plan_version_id": str(version_id), "seq": edit.seq}
                logger.error("an edit was not applied", extra=extra, exc_info=error)
            async with unit_of_work.transaction(context) as connection:
                nothing = {"basis": None, "shares": None}  # its rows, if any, never count
                await adjustments_table.end_edit(connection, edit.id, EditStatus.FAILED, error_code=code, **nothing)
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
    applied edit and of each fold, in order, so that an edit is worked out from the fold before it and not from every
    earlier edit. What is there stays, and an edit that failed adds nothing again. One at a time for a version, whose
    edits must not be applied meanwhile: they would be worked out from what is there. Raises a ProjectionMismatch when
    an edit does not change as many series as it did."""
    again = f":{uuid4()}"  # ClickHouse remembers the inserts whose rows it lost, and would take these for repeats
    async with unit_of_work.transaction(context) as connection:
        edits = await adjustments_table.applied_edits(connection, version_id)
        done = await adjustments_table.progress(connection, version_id)
        folds = await adjustments_table.recorded_folds(connection, version_id)
    ask = partial(Serving(clickhouse, identities).query, context)
    folded = 0

    async def fold(up_to: int) -> None:
        """Make the folds of the edits up to `up_to`, each from the one before."""
        nonlocal folded
        while folds and folds[0][0] <= up_to:
            seq, series = folds.pop(0)
            if await edit_reads.count_added(ask, "plan_folds", version_id, seq) != series:
                edits_in = Progress(seq, tuple(one for one in done.failed if one <= seq), folded=folded)
                if await _add_up(unit_of_work, clickhouse, identities, context, version_id, edits_in, again) != series:
                    raise ProjectionMismatch(f"plan version {version_id}, fold {seq}: replayed on other series")
                beat()
            folded = seq

    for edit in edits:
        await fold(edit.seq - 1)
        if await edit_reads.count_added(ask, "plan_edits", version_id, edit.seq) != edit.series:
            series, _ = await _apply(unit_of_work, clickhouse, identities, context, edit, folded=folded, again=again)
            if series != edit.series:
                raise ProjectionMismatch(f"plan version {version_id}, edit {edit.seq}: replayed on other series")
        beat()
    await fold(done.last)


async def _apply(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    edit: Edit,
    *,
    folded: int | None = None,
    again: str = "",
) -> tuple[int, float]:
    """Write the rows of the edit: the series it changed, and what it added in all. A replay names itself in `again`,
    and in `folded` the last fold before the edit that it has put back."""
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
    hierarchies = {Hierarchy(name): id_ for name, id_ in made_with.items()}
    failed = tuple(seq for seq in done.failed if seq < edit.seq)
    if folded is None:
        folded = done.folded if done.folded < edit.seq else 0
    before = Progress(edit.seq - 1, failed, folded=folded, largest=largest)
    numbers = Numbers(version.id, version.run_id, hierarchies, run.periods, before, run.forecast_table, run.history)
    ask = partial(Serving(clickhouse, identities).query, context)
    keep = partial(_keep, clickhouse, identities, context, "plan_edits", version.id, edit.seq, again=again)
    if edit.change.operation is Operation.UNLOCK:  # also of a lock that failed here: there is nothing to take away
        return 0, 0.0
    if undone is not None:  # nothing that later edits changed is in it, so its rows are what there is to take away
        slices = await edit_reads.read_slices(ask, numbers, edit.change)
        counts = [await edit_reads.count_added(ask, "plan_edits", version.id, undone.seq, part) for part in slices]
        if sum(counts) != undone.series:
            raise ProjectionMismatch(f"plan version {version.id}, edit {undone.seq}: undone without all of its rows")
        await keep(partial(edit_reads.undone_rows, version.id, undone.seq), slices, counts)
        return undone.series, edit.change.value
    if edit.carried_from is not None:
        if made_in is None:
            raise ProjectionMismatch(
                f"plan version {version.id}, edit {edit.seq}: the run it was made for is not loaded"
            )
        if edit.change.demand_type is None and len(run.demand_types) > 1:
            raise DemandTypeRequired("the run has series of several demand types, and the edit names none")
        check_periods(edit.change, made_in.bucket, run.first, run.periods, run.bucket)
    if edit.change.operation is Operation.LOCK:
        if edit.carried_from is not None and not await edit_reads.read_slices(ask, numbers, edit.change):
            raise NothingToSpread("the plan has no series in the scope of this lock of the earlier version")
        return 0, 0.0
    places = span(edit.change.first, edit.change.last, run.first, run.periods, run.bucket)
    async with unit_of_work.transaction(context) as connection:
        held = await locks_around(connection, version.id, hierarchies, edit.change, run, places, up_to=edit.seq - 1)
    numbers = replace(numbers, held=held)
    slices = await edit_reads.read_slices(ask, numbers, edit.change)
    if edit.series is not None and edit.delta is not None and edit.basis is not None and edit.shares is not None:
        # A replay. The scope is not added up again: the last bits of a sum are not the same each time.
        found = Effect.recorded(edit.change, edit.basis, edit.shares, edit.series, edit.delta)
        series, delta = edit.series, edit.delta
        rows = partial(edit_reads.added_rows, numbers, edit.change, places, found)
        changed = [await edit_reads.count_of(ask, *rows(part)) for part in slices]
        if sum(changed) != edit.series:
            raise ProjectionMismatch(f"plan version {version.id}, edit {edit.seq}: replayed on other series")
    else:
        parts, shape = await edit_reads.read_scope(ask, numbers, edit.change, places, slices)
        found = effect(edit.change, Totals.of(parts), shape)
        if edit.change.rule is not None:
            async with unit_of_work.transaction(context) as connection:
                basis, shares = await adjustments_table.keep_shares(connection, edit.id, found.basis, found.shares)
            found = replace(found, basis=basis, shares=shares)
        changed = [one.changed_by(edit.change, found.basis, found.shares) for one in parts]
        series, delta = sum(changed), found.after - found.before
        rows = partial(edit_reads.added_rows, numbers, edit.change, places, found)
    await keep(rows, slices, changed)
    if edit.change.rule is not None:
        added = await edit_reads.sum_added(ask, version.id, edit.seq)
        if abs(added - delta) > tolerance(found.before, found.after):
            raise ProjectionMismatch(f"plan version {version.id}, edit {edit.seq}: its rows do not add up to its total")
    return series, delta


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
        folded = await _add_up(unit_of_work, clickhouse, identities, context, version_id, done)
    except (ClickHouseError, HorizonError) as error:
        if isinstance(error, ClickHouseError) and error.code in RETRYABLE:
            raise
        logger.error("edits were not folded", extra={"plan_version_id": str(version_id)}, exc_info=error)
        return False
    async with unit_of_work.transaction(context) as connection:
        await adjustments_table.record_fold(connection, context.tenant_id, version_id, done.seq, folded)
    return True


async def _add_up(
    unit_of_work: UnitOfWork,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
    done: Progress,
    again: str = "",
) -> int:
    """The fold of the edits up to `done`, in the serving store; how many series it has."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        run = None if version is None else await grid_loads_table.get_run_periods(connection, version.run_id)
    if version is None or run is None:
        raise ProjectionMismatch(f"plan version {version_id}: folded before its run was loaded")
    ask = partial(Serving(clickhouse, identities).query, context)
    numbers = Numbers(version_id, version.run_id, {}, run.periods, done, run.forecast_table)
    slices = await edit_reads.read_slices(ask, numbers, None)
    rows = partial(edit_reads.folded_rows, version_id, done)
    counts = [await edit_reads.count_of(ask, *rows(part)) for part in slices]
    await _keep(clickhouse, identities, context, "plan_folds", version_id, done.seq, rows, slices, counts, again=again)
    return sum(counts)


async def _keep(
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    table: str,
    version_id: UUID,
    seq: int,
    rows: Rows,
    slices: Sequence[Slice],
    expected: Sequence[int],
    *,
    again: str,
) -> None:
    """Insert the rows of each slice, unless they are there, and count them. Raises ProjectionMismatch, also when there
    are rows in no slice."""
    ask = partial(Serving(clickhouse, identities).query, context)
    for part, count in zip(slices, expected, strict=True):
        if not count or await edit_reads.count_added(ask, table, version_id, seq, part):
            continue
        sql, params = rows(part)
        found = await clickhouse.parquet(await identities.reader(context.tenant_id), sql, params)
        block = pq.read_metadata(io.BytesIO(found)).num_rows + 1
        await clickhouse.insert(
            await identities.batch(context.tenant_id),
            f"INSERT INTO {clickhouse.target(table)} (tenant_id, plan_version_id, seq, series_id, {COLUMNS}, added) "  # noqa: S608
            f"SELECT {TENANT}, {{version:UUID}}, {{seq:UInt32}}, series_id, {COLUMNS}, added "
            f"FROM input('series_id UInt64, {_ROWS}, added Array(Float64)') FORMAT Parquet",
            memoryview(found),
            {"version": version_id, "seq": seq},
            {
                "insert_deduplication_token": f"{context.tenant_id}:{version_id}:{seq}:{part.name}{again}",
                "max_insert_threads": 1,
                "max_insert_block_size": block,
                "min_insert_block_size_rows": block,
                "min_insert_block_size_bytes": 0,
            },
        )
        del found  # before the next slice is read
    held = [await edit_reads.count_added(ask, table, version_id, seq, part) for part in slices]
    if held != list(expected) or await edit_reads.count_added(ask, table, version_id, seq) != sum(expected):
        raise ProjectionMismatch(f"plan version {version_id}, {table} {seq}: ClickHouse does not hold its rows")
