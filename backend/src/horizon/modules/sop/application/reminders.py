"""Telling the owners of a stage, and the assignee of a task, of its deadline (issue #45, 05-planning-engine §7).

Each open deadline of a running cycle has a row of `core.due_work`, written with it. The scheduler starts `remind`,
which writes the event of what is to be told now. The worker that delivers the event asks `told_of` whom it tells."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.deadlines import event_id, first_look, look
from horizon.core.outbox import write_event
from horizon.core.permissions import Permission
from horizon.core.schedules import drop_due, put_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.sop.domain.cycle import Stage
from horizon.modules.sop.infrastructure import cycles_table
from horizon.modules.sop.infrastructure.cycles_table import Deadline
from horizon.modules.tenancy import api as tenancy

SOP_DEADLINE_KIND = "sop-deadline"  # the due rows' kind; an item is `stage.<cycle>.<stage>` or `task.<task>`
SOP_DEADLINE_TOPIC = "sop.deadline"


@dataclass(frozen=True, slots=True)
class DeadlineTold:
    cycle_id: UUID
    stage: str
    task_id: UUID | None
    plan_version_id: UUID | None
    scope: str
    user_ids: tuple[str, ...]


def _stage_item(cycle_id: UUID, stage: Stage) -> str:
    return f"stage.{cycle_id}.{stage.value}"


def _task_item(task_id: UUID) -> str:
    return f"task.{task_id}"


async def put_stage(
    connection: AsyncConnection, tenant_id: UUID, cycle_id: UUID, stage: Stage, due_at: datetime
) -> None:
    look_at = first_look(due_at, datetime.now(UTC))
    await put_due(connection, tenant_id, SOP_DEADLINE_KIND, _stage_item(cycle_id, stage), look_at)


async def drop_stage(connection: AsyncConnection, tenant_id: UUID, cycle_id: UUID, stage: Stage) -> None:
    await drop_due(connection, tenant_id, SOP_DEADLINE_KIND, _stage_item(cycle_id, stage))


async def put_task(connection: AsyncConnection, tenant_id: UUID, task_id: UUID, due_at: datetime) -> None:
    look_at = first_look(due_at, datetime.now(UTC))
    await put_due(connection, tenant_id, SOP_DEADLINE_KIND, _task_item(task_id), look_at)


async def drop_task(connection: AsyncConnection, tenant_id: UUID, task_id: UUID) -> None:
    await drop_due(connection, tenant_id, SOP_DEADLINE_KIND, _task_item(task_id))


async def remind(unit_of_work: UnitOfWork, context: TenantContext, item: str, now: datetime) -> datetime | None:
    """The scheduler's starter: write what is to be told now, and say when to look again. None once the deadline has
    passed, or is no longer open. It starts no workflow, since all of it is one short transaction."""
    async with unit_of_work.transaction(context) as connection:
        found = await _open(connection, item)
        if found is None:
            return None
        deadline, _ = found
        phase, next_at = look(deadline.due_at, now)
        if phase is not None:
            payload: dict[str, str | int] = {
                "item": item,
                "round": deadline.round,
                "due_at": deadline.due_at.astimezone(UTC).isoformat(),
                "phase": phase.value,
            }
            id_ = event_id(item, deadline.round, deadline.due_at, phase)
            await write_event(connection, context, id_, SOP_DEADLINE_TOPIC, payload)
        return next_at


async def told_of(connection: AsyncConnection, payload: Mapping[str, object]) -> DeadlineTold | None:
    """Whom the event of a deadline tells: those who can still do something about it. None when the stage was passed,
    the task was ended, or the deadline or round is another meanwhile."""
    found = await _open(connection, str(payload["item"]))
    if found is None:
        return None
    of, assignee = found
    if of.round != payload["round"] or of.due_at != datetime.fromisoformat(str(payload["due_at"])):
        return None
    if assignee is None:
        waiting = await cycles_table.owners_of(connection, of.cycle_id, of.stage)
        can = await tenancy.who_can(connection, waiting, Permission.STAGES_APPROVE)
    else:
        waiting = [assignee]
        can = await tenancy.who_can(connection, waiting, Permission.COMMENTS_WRITE)
    told = tuple(one for one in waiting if one in can)
    return DeadlineTold(of.cycle_id, of.stage.value, of.task_id, of.plan_version_id, of.scope, told)


async def _open(connection: AsyncConnection, item: str) -> tuple[Deadline, str | None] | None:
    """The deadline that the item names, and the assignee of a task."""
    what, _, name = item.partition(".")
    if what == "task":
        return await cycles_table.open_task(connection, UUID(name))
    cycle_id, _, stage = name.partition(".")
    found = await cycles_table.open_stage(connection, UUID(cycle_id), Stage(stage))
    return None if found is None else (found, None)
