"""Ask for an edit of a plan version, for what one would do, or for one to be undone (issues #431 and #31,
05-planning-engine §5): the API's side. The worker applies them (`apply_edits`)."""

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
from horizon.modules.catalog.api import read_hierarchy_lines_in
from horizon.modules.planning.application import grid
from horizon.modules.planning.application.grid import StartLoad, ready
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import (
    YEAR,
    Change,
    Edit,
    EditStatus,
    Effect,
    Lines,
    Operation,
    Rule,
    Totals,
    built_on,
    effect,
    overlap,
    span,
)
from horizon.modules.planning.domain.errors import (
    AdjustmentBuiltOn,
    AdjustmentNotFound,
    AdjustmentsPending,
    AdjustmentStale,
    GridNotReady,
    InvalidAdjustment,
    PlanVersionNotFound,
    PlanVersionWrongState,
)
from horizon.modules.planning.domain.grid import OUTSIDE, Bucket, Filter, GridQuery, Hierarchy, Level, step
from horizon.modules.planning.domain.versions import PlanStatus, PlanVersion
from horizon.modules.planning.infrastructure import adjustments_table, edit_reads, grid_loads_table, versions_table


@dataclass(frozen=True, slots=True)
class Asked:
    """An edit as its author asks for it, in the terms of the grid."""

    operation: Operation
    value: float
    scope: tuple[Filter, ...]
    first: date | None  # None: from the plan's first period, or to its last
    last: date | None
    demand_type: DemandType | None
    rule: Rule = Rule.PROPORTIONAL
    reference_periods: int | None = None  # None, for the rule `reference`: all of the last year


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
    """Raises what a query of the grid raises, PlanVersionWrongState or InvalidAdjustment."""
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
    numbers = edit_reads.Numbers(
        version_id,
        plan.run_id,
        plan.versions,
        plan.run.periods,
        plan.progress,
        plan.run.forecast_table,
        plan.run.history,
    )
    slices = await edit_reads.read_slices(ask, numbers, change)
    try:
        totals, shape = await edit_reads.read_scope(ask, numbers, change, places, slices)
    except GridNotReady:  # a plan loaded before there were histories, or whose own did not load
        await grid.ask_for_load(context, version_id, plan.since_failure, start_load)
    return Measured(version_id, plan.versions, change, Totals.of(totals), shape, plan.progress.seq, plan.run.bucket)


async def preview(unit_of_work: UnitOfWork, context: TenantContext, measured: Measured) -> Preview:
    """What the edit would do now. Raises NothingToSpread or InvalidAdjustment."""
    found = effect(measured.change, measured.totals, measured.shape)
    async with unit_of_work.transaction(context) as connection:
        others = await _overlapping(connection, measured.version_id, measured.hierarchies, measured.change, after=0)
    return Preview(measured, found, tuple(reversed(others)))


async def add_edit_in(
    connection: AsyncConnection, context: TenantContext, measured: Measured, base_seq: int, reason: str, *, actor: Actor
) -> tuple[Edit, list[Edit]]:
    """Add the edit to the version's log, in the caller's transaction, and say which edits its author had not seen
    changed the same scope. Raises AdjustmentStale for a total over such edits (ADR-0018), PlanVersionWrongState,
    NothingToSpread or InvalidAdjustment."""
    await versions_table.lock_version(connection, measured.version_id)
    version = await versions_table.get_version(connection, measured.version_id)
    if version is None:
        raise PlanVersionNotFound("no such plan version")
    _check_draft(version.status)
    progress = await adjustments_table.progress(connection, version.id)
    if base_seq > progress.last:
        raise InvalidAdjustment("the plan version has no edit of this base_seq yet")
    change = measured.change
    unseen = await _overlapping(connection, version.id, measured.hierarchies, change, after=base_seq)
    if unseen and change.operation is Operation.SET_TOTAL:
        raise AdjustmentStale(
            "later edits changed the same scope: look at the current values first",
            current=measured.totals.current,
            seq=measured.seq,
            edits=unseen,
        )
    effect(change, measured.totals, measured.shape)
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
    return edit, unseen


async def undo_edit_in(
    connection: AsyncConnection, context: TenantContext, version_id: UUID, edit_id: UUID, reason: str, *, actor: Actor
) -> Edit:
    """Add an undo of the edit to the version's log, in the caller's transaction. It names no `base_seq`: later edits of
    the same scope are never undone unseen. Raises AdjustmentBuiltOn for an edit that later ones stand on,
    AdjustmentsPending while it or they are being applied, PlanVersionNotFound, AdjustmentNotFound,
    PlanVersionWrongState or, for one that changed nothing, InvalidAdjustment."""
    await versions_table.lock_version(connection, version_id)
    version = await versions_table.get_version(connection, version_id)
    if version is None:
        raise PlanVersionNotFound("no such plan version")
    edit = await adjustments_table.get_edit(connection, version_id, id_=edit_id)
    if edit is None:
        raise AdjustmentNotFound("the plan version has no such edit")
    _check_draft(version.status)
    if edit.status is EditStatus.FAILED:
        raise InvalidAdjustment("the edit failed and changed nothing: there is nothing to undo")
    made_with = await versions_table.hierarchy_version_ids(connection, version_id)
    hierarchies = {Hierarchy(name): id_ for name, id_ in made_with.items()}
    later = await _overlapping(connection, version_id, hierarchies, edit.change, after=edit.seq)
    if edit.delta is None or any(one.status is EditStatus.PENDING for one in later):
        raise AdjustmentsPending("edits of the same scope are still being applied", retry_after=3)
    above = built_on(later)
    if above:
        raise AdjustmentBuiltOn("later edits changed the same scope: undo them first, the newest first", edits=above)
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
    """One page of the version's edits, the newest first."""
    async with unit_of_work.transaction(context) as connection:
        if await versions_table.get_version(connection, version_id) is None:
            raise PlanVersionNotFound("no such plan version")
        return await adjustments_table.read_page(connection, version_id, page)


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
        return await adjustments_table.read_carried(connection, version_id, version.based_on, threshold, page)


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


async def _overlapping(
    connection: AsyncConnection, version_id: UUID, hierarchies: dict[Hierarchy, UUID], change: Change, *, after: int
) -> list[Edit]:
    edits = await adjustments_table.edits_after(connection, version_id, after, change.first, change.last)
    if not edits:
        return []
    lines = await _lines(connection, hierarchies, [change, *(edit.change for edit in edits)])
    return [edit for edit in edits if overlap(change, edit.change, lines)]


async def _lines(
    connection: AsyncConnection, hierarchies: dict[Hierarchy, UUID], changes: Sequence[Change]
) -> dict[Hierarchy, Lines]:
    """The nodes above every code that these edits name."""
    found = {hierarchy: Lines({}, {}) for hierarchy in Hierarchy}
    for hierarchy, version_id in hierarchies.items():
        members, nodes = set[str](), set[str]()
        for one in (one for change in changes for one in change.scope if one.at.hierarchy is hierarchy):
            (members if one.at.level == 1 else nodes).update(one.codes)
        nodes.discard(OUTSIDE)
        if members or nodes:
            found[hierarchy] = Lines(*await read_hierarchy_lines_in(connection, version_id, members, nodes))
    return found
