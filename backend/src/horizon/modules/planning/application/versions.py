"""Plan versions: made from the published forecast run, or from an earlier version with its edits, and moved along
their lifecycle (issues #29 and #433, 05-planning-engine §2 and §5.4). Every change and its audit event are one
transaction."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.http.preconditions import Precondition
from horizon.core.ids import uuid7
from horizon.core.outbox import write_event
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.api import read_latest_hierarchy_versions_in
from horizon.modules.planning.domain.edits import Progress, to_carry
from horizon.modules.planning.domain.errors import (
    AdjustmentsPending,
    DemandReviewOpen,
    PlanInSopCycle,
    PlanVersionNotFound,
    RunOfAnotherScope,
)
from horizon.modules.planning.domain.versions import Move, PlanStatus, PlanVersion, after
from horizon.modules.planning.infrastructure import adjustments_table, demand_reviews_table, versions_table
from horizon.modules.planning.infrastructure.review_due import put_review_reminder

PLAN_VERSION = "plan_version"  # the audit target type
PUBLISHED_TOPIC = "planning.version_published"
_EVENTS = uuid.UUID("5d0c7a52-6f0e-4d5b-9a43-1c8f2be71330")  # namespace of the ids of planning's events
ACTIONS = {
    Move.SUBMIT: "plan_version.submitted",
    Move.REOPEN: "plan_version.reopened",
    Move.PUBLISH: "plan_version.published",
    Move.FREEZE: "plan_version.frozen",
}

# Keeps the run for as long as plans exist and returns its scope; refuses one that is not its scope's published run.
# The forecasting module has it. Its `api.py` needs the `ml` group, which the API's image does not have, so the
# entrypoint passes it in.
PinRun = Callable[[AsyncConnection, TenantContext, UUID], Awaitable[str]]
# Whether a running S&OP cycle has the plan version. The sop module, which builds on this one, has it, so the entrypoint
# passes it in. It is asked under `lock_version`, which a cycle takes too before it takes a plan.
InCycle = Callable[[AsyncConnection, UUID], Awaitable[bool]]


async def create_version_in(
    connection: AsyncConnection, context: TenantContext, run_id: UUID, name: str, *, pin_run: PinRun, actor: Actor
) -> PlanVersion:
    """A new draft on the run, with the latest version of each hierarchy, in the caller's transaction."""
    scope = await pin_run(connection, context, run_id)
    await versions_table.lock_scope(connection, context.tenant_id, scope)
    latest = await read_latest_hierarchy_versions_in(connection)
    return await _create(connection, context, scope, run_id, name, latest, actor=actor)


async def copy_version_in(
    connection: AsyncConnection,
    context: TenantContext,
    version_id: UUID,
    run_id: UUID | None,
    name: str,
    *,
    pin_run: PinRun,
    actor: Actor,
) -> PlanVersion:
    """A new draft with the edits of this version, which does not change, in the caller's transaction. On the same run
    it has the same hierarchy versions, and so the same numbers; on another, which must be the published one of the
    scope, the latest. The worker applies the edits. Raises PlanVersionNotFound, AdjustmentsPending while the version
    has edits to apply, RunOfAnotherScope, or what `pin_run` raises."""
    earlier = await _existing(connection, version_id)
    run_id = run_id or earlier.run_id
    if run_id != earlier.run_id and await pin_run(connection, context, run_id) != earlier.scope:
        raise RunOfAnotherScope(f"the version is of the scope {earlier.scope}, and the run is not")
    await versions_table.lock_scope(connection, context.tenant_id, earlier.scope)
    await versions_table.lock_version(connection, version_id)
    earlier = await _existing(connection, version_id)  # retention may have deleted it meanwhile
    await applied_progress(connection, version_id)
    if run_id == earlier.run_id:
        hierarchies = await versions_table.made_with(connection, version_id)
    else:
        hierarchies = await read_latest_hierarchy_versions_in(connection)
    edits = to_carry(await adjustments_table.applied_edits(connection, version_id), earlier.demand_types or ())
    made = await _create(
        connection, context, earlier.scope, run_id, name, hierarchies, actor=actor, based_on=earlier, edits=len(edits)
    )
    await adjustments_table.carry_edits(connection, context.tenant_id, made.id, edits)
    return made


async def _create(
    connection: AsyncConnection,
    context: TenantContext,
    scope: str,
    run_id: UUID,
    name: str,
    hierarchies: Mapping[str, tuple[UUID, int]],
    *,
    actor: Actor,
    based_on: PlanVersion | None = None,
    edits: int = 0,
) -> PlanVersion:
    """Under `lock_scope`."""
    version_id, number = uuid7(), await versions_table.next_number(connection, scope)
    values = {
        "id": version_id,
        "scope": scope,
        "version": number,
        "name": name,
        "run_id": run_id,
        "based_on": None if based_on is None else based_on.id,
        "created_by": actor.id,
    }
    await versions_table.insert_version(connection, context.tenant_id, values)
    await versions_table.insert_hierarchies(connection, context.tenant_id, version_id, hierarchies)
    details: dict[str, str | int | None] = {"scope": scope, "version": number, "run_id": str(run_id)}
    if based_on is not None:
        details |= {"based_on": str(based_on.id), "edits": edits}
    await record(
        connection,
        context.tenant_id,
        actor,
        "plan_version.created",
        target=(PLAN_VERSION, version_id),
        details=details,
    )
    return await _existing(connection, version_id)


async def move_version(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    move: Move,
    *,
    expected: Precondition,
    actor: Actor,
    in_cycle: InCycle,
) -> PlanVersion:
    """Move the version the caller saw. Publishing one supersedes the scope's published version and writes its
    `planning.version_published` event. One that goes back to draft has its demand review signed again. Raises
    PlanVersionNotFound, PlanVersionWrongState, AdjustmentsPending, PreconditionFailed, for the submission of one
    with a demand review DemandReviewOpen, or, for the publication or reopening of one in a running S&OP cycle,
    PlanInSopCycle, and then changes nothing."""
    async with unit_of_work.transaction(context) as connection:
        version = await version_to_move(connection, context, version_id, move, expected)
        if move is Move.SUBMIT:
            progress = await applied_progress(connection, version_id)
            if await demand_reviews_table.get_review(connection, version_id, progress.last) is not None:
                raise DemandReviewOpen("the plan goes to review when every owner of its demand review signed it off")
        if move in (Move.PUBLISH, Move.REOPEN) and await in_cycle(connection, version_id):
            raise PlanInSopCycle("the stages of the plan's S&OP cycle publish it and send it back")
        return await make_move(connection, context, version, move, actor=actor)


async def version_to_move(
    connection: AsyncConnection, context: TenantContext, version_id: UUID, move: Move, expected: Precondition
) -> PlanVersion:
    """The version the caller saw, which nobody else edits or moves until the transaction ends. Raises
    PlanVersionNotFound, PlanVersionWrongState or PreconditionFailed."""
    version = await lock_plan(connection, context, version_id)
    expected.check(version.tag)
    after(move, version.status)
    return version


async def lock_plan(connection: AsyncConnection, context: TenantContext, version_id: UUID) -> PlanVersion:
    """The version as it is, which nobody else edits or moves until the transaction ends. Raises
    PlanVersionNotFound."""
    scope = (await _existing(connection, version_id)).scope
    await versions_table.lock_scope(connection, context.tenant_id, scope)
    await versions_table.lock_version(connection, version_id)
    return await _existing(connection, version_id)


async def applied_progress(connection: AsyncConnection, version_id: UUID) -> Progress:
    """How far the version's edits are applied: all of them. Raises AdjustmentsPending."""
    progress = await adjustments_table.progress(connection, version_id)
    if progress.pending:
        raise AdjustmentsPending("edits of the version are still being applied", retry_after=3)
    return progress


async def make_move(
    connection: AsyncConnection, context: TenantContext, version: PlanVersion, move: Move, *, actor: Actor
) -> PlanVersion:
    """Move a version that `version_to_move` or `lock_plan` answered, with its audit events and the event of a
    publication. One that goes back to draft has its demand review signed again. The database makes the freeze of a
    published one due (migration 6f2b9d4e8a13)."""
    to = after(move, version.status)
    if move is Move.REOPEN:
        seq = (await adjustments_table.progress(connection, version.id)).last
        review = await demand_reviews_table.get_review(connection, version.id, seq)
        if review is not None:
            await demand_reviews_table.start_round(connection, context.tenant_id, review)
            await put_review_reminder(connection, context.tenant_id, version.id, review.due_at)
    if to is PlanStatus.PUBLISHED:
        replaced = await versions_table.published_version(connection, version.scope)
        if replaced is not None:
            await versions_table.supersede_version(connection, replaced)
            await _record(connection, context, actor, "plan_version.superseded", replaced, by=version.id)
    await versions_table.move_version(connection, version, move, to, actor.id)
    await _record(connection, context, actor, ACTIONS[move], version)
    if to is PlanStatus.PUBLISHED:  # once in a version's life, so its id names the event
        payload: dict[str, str | int] = {
            "plan_version_id": str(version.id),
            "version": version.version,
            "run_id": str(version.run_id),
            "scope": version.scope,
        }
        event_id = uuid.uuid5(_EVENTS, f"{PUBLISHED_TOPIC}:{version.id}")
        await write_event(connection, context, event_id, PUBLISHED_TOPIC, payload)
    return await _existing(connection, version.id)


async def freeze_due_version(
    unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID, *, actor: Actor
) -> bool:
    """Freeze a published version whose first period has begun, for the worker: whether it did. One that was frozen,
    superseded or deleted meanwhile stays as it is."""
    async with unit_of_work.transaction(context) as connection:
        if not await versions_table.freeze_due(connection, version_id, actor.id):
            return False
        await _record(connection, context, actor, ACTIONS[Move.FREEZE], await _existing(connection, version_id))
        return True


async def get_version(unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID) -> PlanVersion:
    async with unit_of_work.transaction(context) as connection:
        return await _existing(connection, version_id)


async def list_versions(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    page: PageParams,
    *,
    scope: str | None = None,
    status: PlanStatus | None = None,
) -> tuple[list[PlanVersion], str | None]:
    """One page of the tenant's versions, the newest first, and the next page's cursor."""
    async with unit_of_work.transaction(context) as connection:
        return await versions_table.read_page(connection, page, scope=scope, status=status)


async def _existing(connection: AsyncConnection, version_id: UUID) -> PlanVersion:
    found = await versions_table.get_version(connection, version_id)
    if found is None:
        raise PlanVersionNotFound("no such plan version")
    return found


async def _record(
    connection: AsyncConnection,
    context: TenantContext,
    actor: Actor,
    action: str,
    version: PlanVersion,
    *,
    by: UUID | None = None,
) -> None:
    details: dict[str, str | int | None] = {"scope": version.scope, "version": version.version}
    if by is not None:
        details["superseded_by"] = str(by)
    await record(connection, context.tenant_id, actor, action, target=(PLAN_VERSION, version.id), details=details)
