"""Ask for an edit of a plan version, for what one would do, or for one to be undone (issues #431 and #31,
05-planning-engine §5), and for a lock or its unlock (issue #506): the API's side. The worker applies them
(`apply_edits`)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import partial
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.clickhouse import Serving
from horizon.core.http.pagination import PageParams
from horizon.core.http.serving import query_serving
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.planning.application import grid
from horizon.modules.planning.application.grid import StartLoad, ready
from horizon.modules.planning.application.inside import check_inside, edits_inside, hierarchies_of, only_inside
from horizon.modules.planning.application.overlaps import locks_around, locks_near, overlapping
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import (
    YEAR,
    Change,
    Edit,
    EditStatus,
    Effect,
    Operation,
    Rule,
    Totals,
    built_on,
    effect,
    span,
)
from horizon.modules.planning.domain.errors import (
    AdjustmentBuiltOn,
    AdjustmentNotFound,
    AdjustmentsPending,
    AdjustmentStale,
    GridNotReady,
    InvalidAdjustment,
    LocksExceedTotal,
    PlanVersionNotFound,
    PlanVersionWrongState,
    ScopeLocked,
)
from horizon.modules.planning.domain.grid import Bucket, Filter, GridQuery, Hierarchy, Level, step
from horizon.modules.planning.domain.locks import Locks, check_room, named
from horizon.modules.planning.domain.versions import PlanStatus, PlanVersion
from horizon.modules.planning.infrastructure import (
    adjustments_table,
    edit_reads,
    grid_loads_table,
    grid_reads,
    versions_table,
)


@dataclass(frozen=True, slots=True)
class Asked:
    """An edit as its author asks for it, in the terms of the grid."""

    operation: Operation
    value: float
    scope: tuple[Filter, ...]
    first: date | None  # None: from the plan's first period, or to its last
    last: date | None
    demand_type: DemandType | None
    rule: Rule | None = Rule.PROPORTIONAL  # None: a lock
    reference_periods: int | None = None  # None, for the rule `reference`: all of the last year


@dataclass(frozen=True, slots=True)
class Cells:
    """Cells of a plan, named as an edit names them."""

    scope: tuple[Filter, ...]
    first: date | None
    last: date | None
    demand_type: DemandType | None


@dataclass(frozen=True, slots=True)
class Measured:
    """An edit, and what its scope adds up to after the edits up to `seq`."""

    version_id: UUID
    hierarchies: dict[Hierarchy, UUID]
    change: Change
    totals: Totals
    shape: Sequence[float]  # what the scope has in each period, for the rules that share between series
    seq: int
    bucket: Bucket  # the length of the run's own periods


@dataclass(frozen=True, slots=True)
class Preview:
    measured: Measured
    effect: Effect
    others: tuple[Edit, ...]  # that changed the same scope, the newest first


async def measure(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    version_id: UUID,
    asked: Asked,
    *,
    start_load: StartLoad,
) -> Measured:
    """Raises what a query of the grid raises, PlanVersionWrongState, InvalidAdjustment, or OutsideDataScope."""
    query = GridQuery((Level(Hierarchy.PRODUCT, 1),), (), asked.scope, None, asked.first, asked.last, asked.demand_type)
    plan = await ready(unit_of_work, context, version_id, query, start_load)
    _check_draft(plan.status)
    places = span(asked.first, asked.last, plan.run.first, plan.run.periods, plan.run.bucket)
    ask = partial(query_serving, serving, context)
    first, last = (
        step(plan.run.first, place, plan.run.bucket) for place in (places.skipped, places.skipped + places.length - 1)
    )
    year, looked = YEAR[plan.run.bucket], asked.reference_periods
    if looked is not None and looked > year:
        raise InvalidAdjustment(f"the history of a plan has its last year: at most {year} periods")
    if asked.rule is Rule.REFERENCE and looked is None:
        looked = year
    change = Change(asked.operation, asked.value, asked.scope, first, last, plan.query.demand_type, asked.rule, looked)
    async with unit_of_work.transaction(context) as connection:
        await check_inside(connection, plan.versions, change.scope)
        held = await locks_around(
            connection, version_id, plan.versions, change, plan.run, places, up_to=plan.progress.seq
        )
    numbers = edit_reads.Numbers(
        version_id,
        plan.run_id,
        plan.versions,
        plan.run.periods,
        plan.progress,
        plan.run.forecast_table,
        plan.run.history,
        held,
    )
    slices = await edit_reads.read_slices(ask, numbers, change)
    try:
        totals, shape = await edit_reads.read_scope(ask, numbers, change, places, slices)
    except GridNotReady:  # a plan loaded before there were histories, or whose own did not load
        await grid.ask_for_load(context, version_id, plan.since_failure, start_load)
    return Measured(version_id, plan.versions, change, Totals.of(totals), shape, plan.progress.seq, plan.run.bucket)


async def preview(unit_of_work: UnitOfWork, context: TenantContext, measured: Measured) -> Preview:
    """What the edit would do now. Raises what `_worked_out` raises."""
    async with unit_of_work.transaction(context) as connection:
        others = await overlapping(connection, measured.version_id, measured.hierarchies, measured.change, after=0)
        found = await _worked_out(connection, measured)
        others = await edits_inside(connection, measured.hierarchies, others)
    return Preview(measured, found, tuple(reversed(others)))


async def add_edit_in(
    connection: AsyncConnection, context: TenantContext, measured: Measured, base_seq: int, reason: str, *, actor: Actor
) -> tuple[Edit, list[Edit]]:
    """Add the edit to the version's log, in the caller's transaction, and say which edits its author had not seen
    changed the same scope, or locked or unlocked some of it. Raises AdjustmentStale for a total or a lock over such
    edits (ADR-0018), PlanVersionWrongState, or what `_worked_out` raises; for a lock, TooManyLocks. Of the edits it
    says only those inside the author's data scope: another one still counts."""
    version = await _draft(connection, measured.version_id)
    progress = await adjustments_table.progress(connection, version.id)
    if base_seq > progress.last:
        raise InvalidAdjustment("the plan version has no edit of this base_seq yet")
    change = measured.change
    unseen = await overlapping(connection, version.id, measured.hierarchies, change, after=base_seq)
    if change.operation is Operation.LOCK:  # another lock changed no number that its author saw
        unseen = [edit for edit in unseen if edit.change.moves]
    shown = await edits_inside(connection, measured.hierarchies, unseen)
    if unseen and change.operation in (Operation.SET_TOTAL, Operation.LOCK):
        raise AdjustmentStale(
            "later edits changed the same scope: look at the current values first",
            current=measured.totals.current + measured.totals.locked,
            seq=measured.seq,
            edits=shown,
        )
    if change.operation is Operation.LOCK:
        if not measured.totals.series + measured.totals.locked_whole:
            raise InvalidAdjustment("the plan has no series in this scope: there is nothing to lock")
        locks = await adjustments_table.locks_in_force(connection, version.id)
        check_room([*(lock.change for lock in locks), change])
    else:
        await _worked_out(connection, measured)
    edit = await adjustments_table.insert_edit(
        connection,
        context.tenant_id,
        version.id,
        change,
        id_=uuid7(),
        seq=progress.last + 1,
        base_seq=base_seq,
        reason=reason,
        by=actor.id,
    )
    await _record(connection, context, version, edit, actor)
    return edit, shown


async def _worked_out(connection: AsyncConnection, measured: Measured) -> Effect:
    """What the edit does to what was measured. Raises NothingToSpread, InvalidAdjustment, ScopeLocked or
    LocksExceedTotal; AdjustmentsPending in place of the last two while an unlock of the scope is being applied."""
    try:
        return effect(measured.change, measured.totals, measured.shape)
    except (ScopeLocked, LocksExceedTotal):
        later = await overlapping(
            connection, measured.version_id, measured.hierarchies, measured.change, after=measured.seq
        )
        if any(edit.change.operation is Operation.UNLOCK for edit in later):
            raise AdjustmentsPending("an unlock of this scope is still being applied", retry_after=3) from None
        raise


async def undo_edit_in(
    connection: AsyncConnection, context: TenantContext, version_id: UUID, edit_id: UUID, reason: str, *, actor: Actor
) -> Edit:
    """Add an undo of the edit to the version's log, in the caller's transaction. It names no `base_seq`: later edits of
    the same scope are never undone unseen. Raises AdjustmentBuiltOn for an edit that later ones stand on,
    AdjustmentsPending while it or they are being applied, PlanVersionNotFound, AdjustmentNotFound,
    PlanVersionWrongState or, for one that changed nothing, InvalidAdjustment. A lock made after the edit stands on it,
    since its cells would change; one that was there before does not, since the edit left them alone. Raises
    OutsideDataScope for an edit that is not wholly inside the caller's."""
    version = await _existing(connection, version_id)
    edit = await adjustments_table.get_edit(connection, version_id, id_=edit_id)
    if edit is None:
        raise AdjustmentNotFound("the plan version has no such edit")
    made_with = await versions_table.hierarchy_version_ids(connection, version_id)
    hierarchies = {Hierarchy(name): id_ for name, id_ in made_with.items()}
    await check_inside(connection, hierarchies, edit.change.scope)
    _check_draft(version.status)
    if not edit.change.moves:
        raise InvalidAdjustment("a lock is taken away by unlocking it, and an unlock by locking again")
    if edit.status is EditStatus.FAILED:
        raise InvalidAdjustment("the edit failed and changed nothing: there is nothing to undo")
    later = await overlapping(connection, version_id, hierarchies, edit.change, after=edit.seq)
    if edit.delta is None or any(one.status is EditStatus.PENDING for one in later):
        raise AdjustmentsPending("edits of the same scope are still being applied", retry_after=3)
    above = built_on(later)
    if above:
        raise AdjustmentBuiltOn(
            "later edits changed the same scope, or locked it: undo or unlock them first, the newest first",
            edits=await edits_inside(connection, hierarchies, above),
        )
    last = (await adjustments_table.progress(connection, version_id)).last
    undo = await adjustments_table.insert_edit(
        connection,
        context.tenant_id,
        version_id,
        replace(edit.change, operation=Operation.UNDO, value=0 - edit.delta, rule=None, reference_periods=None),
        id_=uuid7(),
        seq=last + 1,
        base_seq=last,
        reason=reason,
        by=actor.id,
        undoes=edit.seq,
    )
    await _record(connection, context, version, undo, actor)
    return undo


async def unlock_in(
    connection: AsyncConnection, context: TenantContext, version_id: UUID, lock_id: UUID, reason: str, *, actor: Actor
) -> Edit:
    """Add an unlock to the version's log, in the caller's transaction: the edits after it may change the cells again.
    Any planner may, whoever made the lock. Raises PlanVersionNotFound, AdjustmentNotFound, PlanVersionWrongState or,
    for a lock that is not in force, InvalidAdjustment; OutsideDataScope for one not wholly inside the caller's."""
    version = await _existing(connection, version_id)
    lock = await adjustments_table.get_edit(connection, version_id, id_=lock_id)
    if lock is None or lock.change.operation is not Operation.LOCK:
        raise AdjustmentNotFound("the plan version has no such lock")
    await check_inside(connection, await hierarchies_of(connection, version_id), lock.change.scope)
    _check_draft(version.status)
    if lock.seq not in {one.seq for one in await adjustments_table.locks_in_force(connection, version_id)}:
        raise InvalidAdjustment("the lock is not in force any more")
    last = (await adjustments_table.progress(connection, version_id)).last
    unlock = await adjustments_table.insert_edit(
        connection,
        context.tenant_id,
        version_id,
        replace(lock.change, operation=Operation.UNLOCK),
        id_=uuid7(),
        seq=last + 1,
        base_seq=last,
        reason=reason,
        by=actor.id,
        undoes=lock.seq,
    )
    await _record(connection, context, version, unlock, actor)
    return unlock


async def list_locks(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, page: PageParams
) -> tuple[list[Edit], str | None]:
    """One page of the version's locks in force, the newest first. A page has fewer for a limited caller: those outside
    their data scope are left out of it."""
    async with unit_of_work.transaction(context) as connection:
        if await versions_table.get_version(connection, version_id) is None:
            raise PlanVersionNotFound("no such plan version")
        found, cursor = await adjustments_table.read_locks(connection, version_id, page)
        return await edits_inside(connection, await hierarchies_of(connection, version_id), found), cursor


async def locks_holding(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    version_id: UUID,
    cells: Cells,
    *,
    start_load: StartLoad,
) -> tuple[DemandType | None, list[Edit]]:
    """The demand type of the cells' numbers, and the locks in force that hold any of the cells, the newest first
    (issue #520). The log and the hierarchies leave out those that cannot; whether a series is in both only the store
    knows. Raises what a query of the grid raises, or InvalidAdjustment."""
    query = GridQuery((Level(Hierarchy.PRODUCT, 1),), (), cells.scope, None, cells.first, cells.last, cells.demand_type)
    plan = await ready(unit_of_work, context, version_id, query, start_load)
    places = span(cells.first, cells.last, plan.run.first, plan.run.periods, plan.run.bucket)
    first, last = (
        step(plan.run.first, place, plan.run.bucket) for place in (places.skipped, places.skipped + places.length - 1)
    )
    change = Change(Operation.LOCK, 0.0, cells.scope, first, last, plan.query.demand_type)
    async with unit_of_work.transaction(context) as connection:
        near = await locks_near(connection, version_id, plan.versions, change, up_to=None)
        near = await edits_inside(connection, plan.versions, near)
    if not near:
        return plan.demand_type, []
    locks = Locks.of([lock.change for lock in near])
    covered = await grid_reads.read_covering(serving, context, plan.query, plan.source, plan.versions, locks)
    return plan.demand_type, named(near, covered)[::-1]


async def _existing(connection: AsyncConnection, version_id: UUID) -> PlanVersion:
    """The version, locked until the transaction ends."""
    await versions_table.lock_version(connection, version_id)
    version = await versions_table.get_version(connection, version_id)
    if version is None:
        raise PlanVersionNotFound("no such plan version")
    return version


async def _draft(connection: AsyncConnection, version_id: UUID) -> PlanVersion:
    version = await _existing(connection, version_id)
    _check_draft(version.status)
    return version


async def _record(
    connection: AsyncConnection, context: TenantContext, version: PlanVersion, edit: Edit, actor: Actor
) -> None:
    details: dict[str, str | int | None] = {
        "scope": version.scope,
        "version": version.version,
        "seq": edit.seq,
        "operation": edit.change.operation.value,
    }
    if edit.change.rule is not None:
        details["rule"] = edit.change.rule.value
    if edit.undoes is not None:
        details["undoes"] = edit.undoes
    target = ("plan_version", version.id)
    await record(connection, context.tenant_id, actor, "plan_version.adjusted", target=target, details=details)


async def list_edits(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, page: PageParams
) -> tuple[list[Edit], str | None]:
    """One page of the version's edits, the newest first, without those outside the caller's data scope."""
    async with unit_of_work.transaction(context) as connection:
        if await versions_table.get_version(connection, version_id) is None:
            raise PlanVersionNotFound("no such plan version")
        found, cursor = await adjustments_table.read_page(connection, version_id, page)
        return await edits_inside(connection, await hierarchies_of(connection, version_id), found), cursor


async def list_carried(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, threshold: float, page: PageParams
) -> tuple[list[tuple[Edit, float]], str | None]:
    """One page of the report on the edits that the version took from the one it was made from: those that failed, those
    that were shared by something else than there, and those that add an amount that differs by more than `threshold` of
    what they added there, each with that amount. Raises AdjustmentsPending while one of them is being applied."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        if version.based_on is None:
            return [], None
        if await adjustments_table.carried_pending(connection, version_id):
            raise AdjustmentsPending("edits of the earlier version are still being applied", retry_after=3)
        found, cursor = await adjustments_table.read_carried(connection, version_id, version.based_on, threshold, page)
        hierarchies = await hierarchies_of(connection, version_id)
        return await only_inside(connection, hierarchies, found, lambda one: one[0].change.scope), cursor


async def lost_edits(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, *, after: timedelta = timedelta()
) -> int | None:
    """The version's last edit, when one of its edits has waited longer than `after`: its workflow may have been lost,
    or its load may have failed. None when none has, or while a load that failed is not to be tried again."""
    async with unit_of_work.transaction(context) as connection:
        waited = await adjustments_table.oldest_pending(connection, version_id)
        version = await versions_table.get_version(connection, version_id)
        if waited is None or waited < after or version is None:
            return None
        if await grid_loads_table.get_run_periods(connection, version.run_id) is None:
            since = await grid_loads_table.since_failure(connection, version_id)
            if since is not None and since < grid.FAILED_FOR:
                return None
        return (await adjustments_table.progress(connection, version_id)).last


async def last_edit(unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID) -> int:
    async with unit_of_work.transaction(context) as connection:
        return (await adjustments_table.progress(connection, version_id)).last


def _check_draft(status: PlanStatus) -> None:
    if status is not PlanStatus.DRAFT:
        raise PlanVersionWrongState(f"the version is {status.value}: only a draft is edited")
