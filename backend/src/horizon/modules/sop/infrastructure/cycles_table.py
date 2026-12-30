"""The tables of the `sop` schema (migration 9e4b7d1c6a25). Every function runs inside a tenant transaction; those that
write, under `lock_cycle`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Integer,
    MetaData,
    Row,
    Table,
    Text,
    Uuid,
    and_,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.ids import uuid7
from horizon.modules.sop.domain.cycle import (
    STAGES,
    Cycle,
    CycleStatus,
    Stage,
    StageMove,
    StageMoveKind,
    StageState,
    Task,
    TaskStatus,
)

_metadata = MetaData(schema="sop")
cycles = Table(
    "cycles",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("scope", Text, nullable=False),
    Column("month", Date, nullable=False),
    Column("status", Text),
    Column("stage", Text),
    Column("revision", Integer),
    Column("plan_version_id", Uuid),
    Column("plan_revision", Integer),
    Column("created_at", DateTime(timezone=True)),
    Column("created_by", Text, nullable=False),
    Column("ended_at", DateTime(timezone=True)),
)
stages = Table(
    "stages",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("cycle_id", Uuid, primary_key=True),
    Column("stage", Text, primary_key=True),
    Column("due_at", DateTime(timezone=True), nullable=False),
    Column("round", Integer),
    Column("passed_at", DateTime(timezone=True)),
    Column("passed_by", Text),
)
stage_owners = Table(
    "stage_owners",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("cycle_id", Uuid, primary_key=True),
    Column("stage", Text, primary_key=True),
    Column("user_id", Text, primary_key=True),
)
tasks = Table(
    "tasks",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("cycle_id", Uuid, nullable=False),
    Column("stage", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("assignee", Text, nullable=False),
    Column("due_at", DateTime(timezone=True)),
    Column("status", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("created_by", Text, nullable=False),
    Column("ended_at", DateTime(timezone=True)),
    Column("ended_by", Text),
)
stage_moves = Table(
    "stage_moves",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("cycle_id", Uuid, nullable=False),
    Column("stage", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("round", Integer, nullable=False),
    Column("plan_version_id", Uuid),
    Column("plan_revision", Integer),
    Column("reason", Text),
    Column("made_at", DateTime(timezone=True)),
    Column("made_by", Text, nullable=False),
)


@dataclass(frozen=True, slots=True)
class CycleLine:
    """A cycle in the list: without its owners and tasks."""

    id: UUID
    scope: str
    month: date
    status: CycleStatus
    stage: Stage
    due_at: datetime  # of the current stage
    plan_version_id: UUID | None
    created_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True, slots=True)
class Deadline:
    """An open deadline of a running cycle, and what a notice of it says."""

    cycle_id: UUID
    stage: Stage
    task_id: UUID | None
    round: int
    due_at: datetime
    scope: str
    plan_version_id: UUID | None


# ---- reading ---------------------------------------------------------------------------------------------- #


async def lock_cycle(connection: AsyncConnection, cycle_id: UUID) -> None:
    """Until this transaction ends, no other changes the cycle, its stages or its tasks. Take it before the lock of a
    plan."""
    await connection.execute(select(cycles.c.id).where(cycles.c.id == cycle_id).with_for_update())


async def get_cycle(connection: AsyncConnection, cycle_id: UUID) -> Cycle | None:
    row = (await connection.execute(select(cycles).where(cycles.c.id == cycle_id))).first()
    if row is None:
        return None
    owners: dict[str, list[str]] = {}
    owned = select(stage_owners.c.stage, stage_owners.c.user_id).where(stage_owners.c.cycle_id == cycle_id)
    for one in await connection.execute(owned.order_by(stage_owners.c.user_id)):
        owners.setdefault(one.stage, []).append(one.user_id)
    states = {
        one.stage: StageState(
            Stage(one.stage), one.due_at, one.round, tuple(owners.get(one.stage, ())), one.passed_at, one.passed_by
        )
        for one in await connection.execute(select(stages).where(stages.c.cycle_id == cycle_id))
    }
    found = select(tasks).where(tasks.c.cycle_id == cycle_id).order_by(tasks.c.id)  # time-ordered (uuid7)
    return Cycle(
        id=row.id,
        scope=row.scope,
        month=row.month,
        status=CycleStatus(row.status),
        stage=Stage(row.stage),
        revision=row.revision,
        plan_version_id=row.plan_version_id,
        plan_revision=row.plan_revision,
        created_at=row.created_at,
        created_by=row.created_by,
        ended_at=row.ended_at,
        stages=tuple(states[stage.value] for stage in STAGES),
        tasks=tuple(_task(one) for one in await connection.execute(found)),
    )


def _task(row: Row[Any]) -> Task:
    return Task(
        row.id,
        Stage(row.stage),
        row.title,
        row.assignee,
        row.due_at,
        TaskStatus(row.status),
        row.created_at,
        row.created_by,
        row.ended_at,
        row.ended_by,
    )


async def last_moves(connection: AsyncConnection, cycle_id: UUID, limit: int) -> list[StageMove]:
    """The newest first."""
    query = select(stage_moves).where(stage_moves.c.cycle_id == cycle_id).order_by(stage_moves.c.id.desc()).limit(limit)
    return [
        StageMove(
            Stage(row.stage),
            StageMoveKind(row.kind),
            row.round,
            row.plan_version_id,
            row.plan_revision,
            row.reason,
            row.made_at,
            row.made_by,
        )
        for row in await connection.execute(query)
    ]


async def read_page(
    connection: AsyncConnection, page: PageParams, *, scope: str | None, status: CycleStatus | None
) -> tuple[list[CycleLine], str | None]:
    """The newest first."""
    current = and_(
        stages.c.tenant_id == cycles.c.tenant_id, stages.c.cycle_id == cycles.c.id, stages.c.stage == cycles.c.stage
    )
    query = select(cycles, stages.c.due_at).join(stages, current)
    if scope is not None:
        query = query.where(cycles.c.scope == scope)
    if status is not None:
        query = query.where(cycles.c.status == status.value)
    rows, cursor = await paginate(
        connection,
        query,
        [cycles.c.created_at, cycles.c.id],
        page,
        query_id=query_digest("sop.cycles", scope or "", status.value if status else ""),
        descending=True,
    )
    return [
        CycleLine(
            row.id,
            row.scope,
            row.month,
            CycleStatus(row.status),
            Stage(row.stage),
            row.due_at,
            row.plan_version_id,
            row.created_at,
            row.ended_at,
        )
        for row in rows
    ], cursor


async def running_with(connection: AsyncConnection, plan_version_id: UUID) -> UUID | None:
    """The running cycle that has the plan version. Ask under the plan version's lock."""
    query = select(cycles.c.id).where(
        cycles.c.plan_version_id == plan_version_id, cycles.c.status == CycleStatus.RUNNING.value
    )
    found: UUID | None = (await connection.execute(query)).scalar()
    return found


async def open_stage(connection: AsyncConnection, cycle_id: UUID, stage: Stage) -> Deadline | None:
    """The deadline of a stage that is still to pass."""
    query = _of_running(stages.c.round, stages.c.due_at).where(
        cycles.c.id == cycle_id, stages.c.stage == stage.value, stages.c.passed_at.is_(None)
    )
    row = (await connection.execute(query)).first()
    if row is None:
        return None
    return Deadline(cycle_id, stage, None, row.round, row.due_at, row.scope, row.plan_version_id)


async def open_task(connection: AsyncConnection, task_id: UUID) -> tuple[Deadline, str] | None:
    """The deadline of an open task and its assignee."""
    query = (
        _of_running(cycles.c.id, stages.c.stage, stages.c.round, tasks.c.due_at, tasks.c.assignee)
        .join(
            tasks,
            and_(
                tasks.c.tenant_id == stages.c.tenant_id,
                tasks.c.cycle_id == stages.c.cycle_id,
                tasks.c.stage == stages.c.stage,
            ),
        )
        .where(tasks.c.id == task_id, tasks.c.status == TaskStatus.OPEN.value, tasks.c.due_at.is_not(None))
    )
    row = (await connection.execute(query)).first()
    if row is None:
        return None
    of = Deadline(row.id, Stage(row.stage), task_id, row.round, row.due_at, row.scope, row.plan_version_id)
    return of, row.assignee


def _of_running(*columns: Any) -> Any:  # noqa: ANN401 - a Select of whatever columns are asked for
    """The stages of running cycles, with the cycle's scope and plan."""
    return (
        select(cycles.c.scope, cycles.c.plan_version_id, *columns)
        .join(stages, and_(stages.c.tenant_id == cycles.c.tenant_id, stages.c.cycle_id == cycles.c.id))
        .where(cycles.c.status == CycleStatus.RUNNING.value)
    )


async def owners_of(connection: AsyncConnection, cycle_id: UUID, stage: Stage) -> list[str]:
    query = select(stage_owners.c.user_id).where(
        stage_owners.c.cycle_id == cycle_id, stage_owners.c.stage == stage.value
    )
    return list((await connection.execute(query.order_by(stage_owners.c.user_id))).scalars())


# ---- writing ---------------------------------------------------------------------------------------------- #


async def add_cycle(
    connection: AsyncConnection,
    tenant_id: UUID,
    cycle_id: UUID,
    scope: str,
    month: date,
    planned: Mapping[Stage, tuple[Sequence[str], datetime]],
    by: str,
) -> bool:
    """False, and nothing written, when the scope has a cycle of that month."""
    values = {"tenant_id": tenant_id, "id": cycle_id, "scope": scope, "month": month, "created_by": by}
    made = await connection.execute(insert(cycles).values(**values).on_conflict_do_nothing())
    if made.rowcount == 0:
        return False
    of = {"tenant_id": tenant_id, "cycle_id": cycle_id}
    await connection.execute(
        insert(stages), [{**of, "stage": stage.value, "due_at": due_at} for stage, (_, due_at) in planned.items()]
    )
    await connection.execute(
        insert(stage_owners),
        [{**of, "stage": stage.value, "user_id": one} for stage, (owners, _) in planned.items() for one in owners],
    )
    return True


async def change_cycle(connection: AsyncConnection, cycle: Cycle, **values: object) -> None:
    """The next revision of the cycle, with these values."""
    await connection.execute(
        update(cycles).where(cycles.c.id == cycle.id).values(revision=cycle.revision + 1, **values)
    )


async def set_stage(
    connection: AsyncConnection, tenant_id: UUID, cycle_id: UUID, stage: Stage, owners: Sequence[str], due_at: datetime
) -> None:
    of = and_(stages.c.cycle_id == cycle_id, stages.c.stage == stage.value)
    await connection.execute(update(stages).where(of).values(due_at=due_at))
    of = and_(stage_owners.c.cycle_id == cycle_id, stage_owners.c.stage == stage.value)
    await connection.execute(delete(stage_owners).where(of, stage_owners.c.user_id.not_in(owners)))
    rows = [{"tenant_id": tenant_id, "cycle_id": cycle_id, "stage": stage.value, "user_id": one} for one in owners]
    await connection.execute(insert(stage_owners).on_conflict_do_nothing(), rows)


async def pass_stage(connection: AsyncConnection, cycle_id: UUID, stage: Stage, by: str) -> None:
    of = and_(stages.c.cycle_id == cycle_id, stages.c.stage == stage.value)
    await connection.execute(update(stages).where(of).values(passed_at=func.now(), passed_by=by))


async def reopen_stages(connection: AsyncConnection, cycle_id: UUID, again: Sequence[Stage]) -> None:
    of = and_(stages.c.cycle_id == cycle_id, stages.c.stage.in_([one.value for one in again]))
    values = {"round": stages.c.round + 1, "passed_at": None, "passed_by": None}
    await connection.execute(update(stages).where(of).values(**values))


async def add_move(
    connection: AsyncConnection,
    tenant_id: UUID,
    cycle: Cycle,
    stage: Stage,
    kind: StageMoveKind,
    plan_revision: int | None,
    by: str,
    reason: str | None = None,
) -> None:
    """Of the stage as `cycle` has it."""
    await connection.execute(
        insert(stage_moves).values(
            tenant_id=tenant_id,
            id=uuid7(),
            cycle_id=cycle.id,
            stage=stage.value,
            kind=kind.value,
            round=cycle.state(stage).round,
            plan_version_id=cycle.plan_version_id,
            plan_revision=plan_revision,
            reason=reason,
            made_by=by,
        )
    )


async def add_task(
    connection: AsyncConnection,
    tenant_id: UUID,
    cycle_id: UUID,
    task_id: UUID,
    stage: Stage,
    title: str,
    assignee: str,
    due_at: datetime | None,
    by: str,
) -> None:
    of = {"tenant_id": tenant_id, "id": task_id, "cycle_id": cycle_id, "stage": stage.value}
    await connection.execute(insert(tasks).values(**of, title=title, assignee=assignee, due_at=due_at, created_by=by))


async def change_task(
    connection: AsyncConnection, task_id: UUID, title: str, assignee: str, due_at: datetime | None
) -> None:
    values = {"title": title, "assignee": assignee, "due_at": due_at}
    await connection.execute(update(tasks).where(tasks.c.id == task_id).values(**values))


async def move_task(connection: AsyncConnection, task_id: UUID, to: TaskStatus, by: str) -> None:
    ended = to is not TaskStatus.OPEN
    values = {"status": to.value, "ended_at": func.now() if ended else None, "ended_by": by if ended else None}
    await connection.execute(update(tasks).where(tasks.c.id == task_id).values(**values))
