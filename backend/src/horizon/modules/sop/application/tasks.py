"""The tasks of a cycle's stages (issue #45, 05-planning-engine §7). They hold the gate of their stage while open. The
rows of `core.due_work` that remind their assignees are written with them."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.errors import Forbidden
from horizon.core.ids import uuid7
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.sop.application import reminders
from horizon.modules.sop.application.cycles import Shown, existing, lock, note, shown
from horizon.modules.sop.domain.cycle import Cycle, Stage, TaskMove, TaskStatus, check_deadline
from horizon.modules.sop.domain.errors import SopTaskWrongState, UnknownSopMember
from horizon.modules.sop.infrastructure import cycles_table
from horizon.modules.tenancy import api as tenancy

ACTIONS = {
    TaskMove.COMPLETE: "sop_task.completed",
    TaskMove.REOPEN: "sop_task.reopened",
    TaskMove.CANCEL: "sop_task.cancelled",
}


@dataclass(frozen=True, slots=True)
class TaskPlan:
    title: str
    assignee: str
    due_at: datetime | None


async def add_task_in(
    connection: AsyncConnection,
    context: TenantContext,
    cycle_id: UUID,
    stage: Stage,
    plan: TaskPlan,
    *,
    actor: Actor,
    manages: bool,
) -> Shown:
    """A task of a stage that was not passed, in the caller's transaction. `manages`: the caller runs the cycles.
    Raises Forbidden, SopStagePassed, TooManySopTasks, UnknownSopMember or InvalidSopCycle."""
    cycle = await lock(connection, cycle_id)
    cycle.check_open(stage)
    _check_leads(cycle, stage, actor, manages)
    cycle.check_room(stage)
    await _check_assignee(connection, plan.assignee)
    if plan.due_at is not None:
        check_deadline(plan.due_at, datetime.now(UTC))
    task_id = uuid7()
    await cycles_table.add_task(
        connection, context.tenant_id, cycle_id, task_id, stage, plan.title, plan.assignee, plan.due_at, actor.id
    )
    if plan.due_at is not None:
        await reminders.put_task(connection, context.tenant_id, task_id, plan.due_at)
    return await _changed(connection, context, cycle, "sop_task.created", stage, task_id, actor)


async def change_task(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    cycle_id: UUID,
    task_id: UUID,
    changes: dict[str, object],
    *,
    actor: Actor,
    manages: bool,
) -> Shown:
    """Another title, assignee or deadline for an open task: those of `changes`. Raises what `add_task_in` does, or
    SopTaskWrongState."""
    async with unit_of_work.transaction(context) as connection:
        cycle = await lock(connection, cycle_id)
        task = cycle.task(task_id)
        cycle.check_open(task.stage)
        _check_leads(cycle, task.stage, actor, manages)
        if task.status is not TaskStatus.OPEN:
            raise SopTaskWrongState(f"the task is {task.status.value}: only an open one changes")
        before = TaskPlan(task.title, task.assignee, task.due_at)
        plan = TaskPlan(**{"title": task.title, "assignee": task.assignee, "due_at": task.due_at, **changes})  # type: ignore[arg-type]
        if plan == before:
            return await shown(connection, cycle)
        if plan.assignee != before.assignee:
            await _check_assignee(connection, plan.assignee)
        await cycles_table.change_task(connection, task_id, plan.title, plan.assignee, plan.due_at)
        if plan.due_at is None:
            await reminders.drop_task(connection, context.tenant_id, task_id)
        elif plan.due_at != before.due_at:
            check_deadline(plan.due_at, datetime.now(UTC))
            await reminders.put_task(connection, context.tenant_id, task_id, plan.due_at)
        return await _changed(connection, context, cycle, "sop_task.changed", task.stage, task_id, actor)


async def move_task(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    cycle_id: UUID,
    task_id: UUID,
    move: TaskMove,
    *,
    actor: Actor,
    manages: bool,
) -> Shown:
    """Mark a task done or not done, as its assignee or an owner of its stage, or cancel it, as who may change it."""
    async with unit_of_work.transaction(context) as connection:
        cycle = await lock(connection, cycle_id)
        task = cycle.task(task_id)
        cycle.check_open(task.stage)
        if move is TaskMove.CANCEL:
            _check_leads(cycle, task.stage, actor, manages)
        elif actor.id != task.assignee and actor.id not in cycle.state(task.stage).owners:
            raise Forbidden("only the task's assignee or an owner of its stage does this")
        to = task.after(move)
        await cycles_table.move_task(connection, task_id, to, actor.id)
        if task.due_at is not None:
            if to is TaskStatus.OPEN:
                await reminders.put_task(connection, context.tenant_id, task_id, task.due_at)
            else:
                await reminders.drop_task(connection, context.tenant_id, task_id)
        return await _changed(connection, context, cycle, ACTIONS[move], task.stage, task_id, actor)


async def _changed(
    connection: AsyncConnection,
    context: TenantContext,
    cycle: Cycle,
    action: str,
    stage: Stage,
    task_id: UUID,
    actor: Actor,
) -> Shown:
    """A task changes its cycle's revision: who passes a stage saw the tasks as they are."""
    await cycles_table.change_cycle(connection, cycle)
    await note(connection, context, actor, action, cycle, {"stage": stage.value, "task_id": str(task_id)})
    return await shown(connection, await existing(connection, cycle.id))


def _check_leads(cycle: Cycle, stage: Stage, actor: Actor, manages: bool) -> None:  # noqa: FBT001 - as the caller has it
    if not manages and actor.id not in cycle.state(stage).owners:
        raise Forbidden("only an owner of the stage, or who configures the cycles, does this")


async def _check_assignee(connection: AsyncConnection, user_id: str) -> None:
    """An active member who can mark the task done."""
    members = await tenancy.read_colleagues(connection, [user_id])
    if user_id not in members or not tenancy.can(members[user_id], Permission.COMMENTS_WRITE):
        raise UnknownSopMember("the assignee is no active member of the tenant who may work on tasks")
