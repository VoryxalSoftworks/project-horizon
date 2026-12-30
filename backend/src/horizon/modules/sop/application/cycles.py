"""S&OP cycles (issue #45, 05-planning-engine §7): made with five stages, passed stage by stage, reopened, and ended by
the publication of their plan. Every change, its audit event and its reminders are one transaction, under the cycle's
lock. A change of the plan is the planning module's own, in the same transaction, under the locks it always takes."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.errors import Forbidden
from horizon.core.http.pagination import PageParams
from horizon.core.http.preconditions import Precondition
from horizon.core.ids import uuid7
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.planning import api as planning
from horizon.modules.sop.application import reminders
from horizon.modules.sop.domain.cycle import (
    STAGES,
    Cycle,
    CycleStatus,
    Stage,
    StageMove,
    StageMoveKind,
    check_deadline,
    check_order,
    check_owners,
)
from horizon.modules.sop.domain.errors import (
    InvalidSopCycle,
    SopCycleExists,
    SopCycleNotFound,
    SopPlanChanged,
    SopPlanNotReady,
    SopPlanRefused,
    UnknownSopMember,
)
from horizon.modules.sop.infrastructure import cycles_table
from horizon.modules.sop.infrastructure.cycles_table import CycleLine
from horizon.modules.tenancy import api as tenancy

SOP_CYCLE = "sop_cycle"  # the audit target type
MOVES_SHOWN = 50  # passes and reopenings that a cycle is read with, the newest


@dataclass(frozen=True, slots=True)
class StagePlan:
    owners: Sequence[str]
    due_at: datetime


@dataclass(frozen=True, slots=True)
class Shown:
    """A cycle, its newest passes and reopenings, and the members among the people it names."""

    cycle: Cycle
    moves: list[StageMove]
    people: dict[str, tenancy.Member]


async def create_cycle_in(
    connection: AsyncConnection,
    context: TenantContext,
    scope: str,
    month: date,
    planned: Mapping[Stage, StagePlan],
    *,
    actor: Actor,
) -> Shown:
    """A cycle at its first stage, in the caller's transaction. Raises InvalidSopCycle, UnknownSopMember or
    SopCycleExists."""
    if set(planned) != set(STAGES):
        raise InvalidSopCycle("a cycle has the five stages, each once")
    owners = {stage: check_owners(planned[stage].owners) for stage in STAGES}
    now = datetime.now(UTC)
    for stage in STAGES:
        check_deadline(planned[stage].due_at, now)
    check_order([planned[stage].due_at for stage in STAGES])
    await _check_owners_may(connection, owners)
    cycle_id = uuid7()
    rows = {stage: (owners[stage], planned[stage].due_at) for stage in STAGES}
    if not await cycles_table.add_cycle(connection, context.tenant_id, cycle_id, scope, month, rows, actor.id):
        raise SopCycleExists("the scope has a cycle of that month: cancel it first, or go on with it")
    for stage in STAGES:
        await reminders.put_stage(connection, context.tenant_id, cycle_id, stage, planned[stage].due_at)
    cycle = await existing(connection, cycle_id)
    await note(connection, context, actor, "sop_cycle.created", cycle, {"month": month.isoformat()})
    return await shown(connection, cycle)


async def get_cycle(unit_of_work: UnitOfWork, context: TenantContext, cycle_id: UUID) -> Shown:
    async with unit_of_work.transaction(context) as connection:
        return await shown(connection, await existing(connection, cycle_id))


async def list_cycles(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    page: PageParams,
    *,
    scope: str | None = None,
    status: CycleStatus | None = None,
) -> tuple[list[CycleLine], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await cycles_table.read_page(connection, page, scope=scope, status=status)


async def set_stage(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    cycle_id: UUID,
    stage: Stage,
    planned: StagePlan,
    *,
    expected: Precondition,
    actor: Actor,
) -> Shown:
    """Other owners or another deadline for a stage that was not passed. The same ones again change nothing. Raises
    InvalidSopCycle or UnknownSopMember."""
    owners = check_owners(planned.owners)
    async with unit_of_work.transaction(context) as connection:
        cycle = await lock(connection, cycle_id, expected)
        cycle.check_open(stage)
        before = cycle.state(stage)
        others, moved = set(owners) != set(before.owners), planned.due_at != before.due_at
        if not others and not moved:
            return await shown(connection, cycle)
        if others:  # the same ones stay, also when one may approve no more: then only the deadline can change
            await _check_owners_may(connection, {stage: owners})
        if moved:
            check_deadline(planned.due_at, datetime.now(UTC))
            check_order(
                [planned.due_at if one is stage else cycle.state(one).due_at for one in STAGES if not cycle.passed(one)]
            )
        await cycles_table.set_stage(connection, context.tenant_id, cycle_id, stage, owners, planned.due_at)
        if moved:
            await reminders.put_stage(connection, context.tenant_id, cycle_id, stage, planned.due_at)
        await cycles_table.change_cycle(connection, cycle)
        due_at = planned.due_at.astimezone(UTC).isoformat()
        details = {"stage": stage.value, "owners": len(owners), "due_at": due_at}
        await note(connection, context, actor, "sop_stage.set", cycle, details)
        return await shown(connection, await existing(connection, cycle_id))


async def set_plan(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    cycle_id: UUID,
    plan_version_id: UUID,
    *,
    expected: Precondition,
    actor: Actor,
) -> Shown:
    """Take a plan version of the scope into the cycle, or another one, while demand is its current stage. From then on
    only the cycle publishes or reopens it. Raises SopPlanRefused or the planning module's PlanVersionNotFound."""
    async with unit_of_work.transaction(context) as connection:
        cycle = await lock(connection, cycle_id, expected)
        cycle.check_turn(Stage.DEMAND)
        plan = await planning.lock_plan(connection, context, plan_version_id)
        if cycle.plan_version_id == plan_version_id:
            return await shown(connection, cycle)
        if plan.scope != cycle.scope:
            raise SopPlanRefused(f"the cycle is of the scope {cycle.scope}, and the plan is not")
        if plan.status not in (planning.PlanStatus.DRAFT, planning.PlanStatus.IN_REVIEW):
            raise SopPlanRefused(f"the plan is {plan.status.value}: a cycle takes a draft or one in review")
        if await cycles_table.running_with(connection, plan_version_id) is not None:
            raise SopPlanRefused("another running cycle has the plan")
        await cycles_table.change_cycle(connection, cycle, plan_version_id=plan_version_id)
        details: dict[str, str | int] = {"plan_version_id": str(plan_version_id), "version": plan.version}
        await note(connection, context, actor, "sop_cycle.planned", cycle, details)
        return await shown(connection, await existing(connection, cycle_id))


async def pass_stage(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    cycle_id: UUID,
    stage: Stage,
    *,
    expected: Precondition,
    actor: Actor,
    permissions: Collection[Permission],
) -> Shown:
    """Pass the current stage as one of its owners. The last one publishes the plan. Raises Forbidden, SopTasksOpen,
    SopPlanNotReady or SopPlanChanged, and then changes nothing."""
    async with unit_of_work.transaction(context) as connection:
        cycle = await lock(connection, cycle_id, expected)
        cycle.check_turn(stage)
        if actor.id not in cycle.state(stage).owners:
            raise Forbidden("only an owner of the stage passes it")
        if stage is Stage.PUBLISH and Permission.PLANS_PUBLISH not in permissions:
            raise Forbidden(f"your roles do not grant {Permission.PLANS_PUBLISH}")
        cycle.check_gate(stage)
        plan = await _plan_in_review(connection, context, cycle)
        await cycles_table.add_move(
            connection, context.tenant_id, cycle, stage, StageMoveKind.PASSED, plan.revision, actor.id
        )
        await cycles_table.pass_stage(connection, cycle_id, stage, actor.id)
        await reminders.drop_stage(
            connection, context.tenant_id, cycle_id, stage
        )  # its tasks are ended: they have none
        if stage is Stage.PUBLISH:
            await planning.make_move(connection, context, plan, planning.Move.PUBLISH, actor=actor)
            ended = {"status": CycleStatus.PUBLISHED.value, "ended_at": datetime.now(UTC)}
            await cycles_table.change_cycle(connection, cycle, **ended)
        else:
            after = STAGES[stage.place + 1]
            values = {"stage": after.value, "plan_revision": plan.revision}
            await cycles_table.change_cycle(connection, cycle, **values)
        details = {"stage": stage.value, "round": cycle.state(stage).round, "plan_version_id": str(plan.id)}
        await note(connection, context, actor, "sop_stage.passed", cycle, details)
        return await shown(connection, await existing(connection, cycle_id))


async def reopen_stage(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    cycle_id: UUID,
    stage: Stage,
    reason: str,
    *,
    expected: Precondition,
    actor: Actor,
) -> Shown:
    """Go back to a stage: it and those after it are passed again. Reopening demand sends the plan back to draft, where
    its demand review, if it has one, is signed again. Raises SopStageNotPassed."""
    async with unit_of_work.transaction(context) as connection:
        cycle = await lock(connection, cycle_id, expected)
        cycle.check_running()
        plan = None
        if stage is Stage.DEMAND and cycle.plan_version_id is not None:
            plan = await planning.lock_plan(connection, context, cycle.plan_version_id)
        in_review = plan is not None and plan.status is planning.PlanStatus.IN_REVIEW
        again = cycle.reopened(stage, plan_in_review=in_review)
        await cycles_table.add_move(
            connection,
            context.tenant_id,
            cycle,
            stage,
            StageMoveKind.REOPENED,
            cycle.plan_revision if plan is None else plan.revision,
            actor.id,
            reason,
        )
        await cycles_table.reopen_stages(connection, cycle_id, again)
        for one in again:
            await reminders.put_stage(connection, context.tenant_id, cycle_id, one, cycle.state(one).due_at)
        values: dict[str, object] = {"stage": stage.value}
        if stage is Stage.DEMAND:
            values["plan_revision"] = None
            if plan is not None and in_review:
                await planning.make_move(connection, context, plan, planning.Move.REOPEN, actor=actor)
        await cycles_table.change_cycle(connection, cycle, **values)
        details = {"stage": stage.value, "stages": len(again)}
        await note(connection, context, actor, "sop_stage.reopened", cycle, details)
        return await shown(connection, await existing(connection, cycle_id))


async def cancel_cycle(
    unit_of_work: UnitOfWork, context: TenantContext, cycle_id: UUID, *, expected: Precondition, actor: Actor
) -> Shown:
    """End a cycle without a publication. Its plan stays as it is, and is published or reopened directly again."""
    async with unit_of_work.transaction(context) as connection:
        cycle = await lock(connection, cycle_id, expected)
        cycle.check_running()
        for stage in STAGES:
            await reminders.drop_stage(connection, context.tenant_id, cycle_id, stage)
        for task in cycle.tasks:
            await reminders.drop_task(connection, context.tenant_id, task.id)
        ended = {"status": CycleStatus.CANCELLED.value, "ended_at": datetime.now(UTC)}
        await cycles_table.change_cycle(connection, cycle, **ended)
        await note(connection, context, actor, "sop_cycle.cancelled", cycle, {"stage": cycle.stage.value})
        return await shown(connection, await existing(connection, cycle_id))


async def in_running_cycle(connection: AsyncConnection, plan_version_id: UUID) -> bool:
    """Whether a running cycle has the plan version: the planning module's `InCycle`."""
    return await cycles_table.running_with(connection, plan_version_id) is not None


# ---- what the tasks use too ------------------------------------------------------------------------------- #


async def lock(connection: AsyncConnection, cycle_id: UUID, expected: Precondition | None = None) -> Cycle:
    """The cycle the caller saw, which nobody else changes until the transaction ends. Raises SopCycleNotFound or
    PreconditionFailed."""
    await cycles_table.lock_cycle(connection, cycle_id)
    cycle = await existing(connection, cycle_id)
    if expected is not None:
        expected.check(cycle.tag)
    return cycle


async def existing(connection: AsyncConnection, cycle_id: UUID) -> Cycle:
    found = await cycles_table.get_cycle(connection, cycle_id)
    if found is None:
        raise SopCycleNotFound("no such S&OP cycle")
    return found


async def shown(connection: AsyncConnection, cycle: Cycle) -> Shown:
    moves = await cycles_table.last_moves(connection, cycle.id, MOVES_SHOWN)
    named = {cycle.created_by, *(move.made_by for move in moves)}
    for state in cycle.stages:
        named |= {*state.owners, *([state.passed_by] if state.passed_by else [])}
    for task in cycle.tasks:
        named |= {task.assignee, task.created_by, *([task.ended_by] if task.ended_by else [])}
    return Shown(cycle, moves, await tenancy.read_colleagues(connection, named))


async def note(
    connection: AsyncConnection,
    context: TenantContext,
    actor: Actor,
    action: str,
    cycle: Cycle,
    more: Mapping[str, str | int],
) -> None:
    """The cycle is the target. No title or reason is in the log: they are in the cycle's own rows."""
    details: dict[str, str | int | None] = {"scope": cycle.scope, **more}
    await record(connection, context.tenant_id, actor, action, target=(SOP_CYCLE, cycle.id), details=details)


async def _check_owners_may(connection: AsyncConnection, owners: Mapping[Stage, Sequence[str]]) -> None:
    """Every owner may approve stages today, and those of the last stage may publish plans too."""
    members = await tenancy.read_colleagues(connection, {one for of_stage in owners.values() for one in of_stage})
    for stage, of_stage in owners.items():
        needed = [Permission.STAGES_APPROVE, *([Permission.PLANS_PUBLISH] if stage is Stage.PUBLISH else [])]
        if not all(
            one in members and tenancy.can(members[one], permission) for one in of_stage for permission in needed
        ):
            raise UnknownSopMember(
                f"an owner of the stage {stage.value} is no active member of the tenant who may pass it"
            )


async def _plan_in_review(connection: AsyncConnection, context: TenantContext, cycle: Cycle) -> planning.PlanVersion:
    """The cycle's plan, locked: in review and, after the demand stage, as it passed that stage."""
    if cycle.plan_version_id is None:
        raise SopPlanNotReady("the cycle has no plan yet")
    plan = await planning.lock_plan(connection, context, cycle.plan_version_id)
    if cycle.stage is not Stage.DEMAND and plan.revision != cycle.plan_revision:
        raise SopPlanChanged("the plan was moved after the demand stage: reopen that stage")
    if plan.status is not planning.PlanStatus.IN_REVIEW:
        raise SopPlanNotReady(f"the plan is {plan.status.value}: it is submitted, or signed off, first")
    return plan
