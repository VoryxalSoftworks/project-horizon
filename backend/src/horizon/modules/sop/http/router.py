"""HTTP routes of S&OP cycles (issue #45, 05-planning-engine §7, 09-api-design §4). Keep handlers thin.

- `sop_templates.configure`, the planning admin, makes a cycle, sets the owners and deadlines of its stages, and cancels
  it. `consensus.edit` gives it its plan. An owner of a stage with `stages.approve` passes it, for the last one with
  `plans.publish` too. `plans.publish` reopens a stage.
- An owner of a stage, or the planning admin, has tasks made and changed. Their assignees mark them done.
- A change of a cycle or a stage takes the cycle's `ETag` (`If-Match`): who passes a stage saw its tasks and its plan.
- The answers have the addresses of members, so an API key gets none."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import Forbidden
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity, RequestIdentity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.planning.api import PlanVersionNotFound, tell_plan
from horizon.modules.sop.application import cycles, tasks
from horizon.modules.sop.application.cycles import Shown, StagePlan
from horizon.modules.sop.application.tasks import TaskPlan
from horizon.modules.sop.domain.cycle import (
    MAX_OWNERS,
    Cycle,
    CycleStatus,
    Stage,
    StageMove,
    StageMoveKind,
    Task,
    TaskMove,
    TaskStatus,
)
from horizon.modules.sop.domain.errors import (
    InvalidSopCycle,
    SopCycleExists,
    SopCycleNotFound,
    SopCycleOver,
    SopPlanChanged,
    SopPlanNotReady,
    SopPlanRefused,
    SopStageNotCurrent,
    SopStageNotPassed,
    SopStagePassed,
    SopTaskNotFound,
    SopTasksOpen,
    SopTaskWrongState,
    TooManySopTasks,
    UnknownSopMember,
)
from horizon.modules.sop.infrastructure.cycles_table import CycleLine
from horizon.modules.tenancy import api as tenancy


@raises(Forbidden)
async def _person(identity: Identity) -> None:
    """An API key gets `403 forbidden`: owners and assignees are people, named with their addresses."""
    if identity.is_key:
        raise Forbidden("an API key does not use S&OP cycles")


router = api_router(tags=["sop"])

PERSON = Depends(_person)
READ = Depends(require_permission(Permission.DATA_READ))
RUN = Depends(require_permission(Permission.SOP_TEMPLATES_CONFIGURE))
PLAN = Depends(require_permission(Permission.CONSENSUS_EDIT))
APPROVE = Depends(require_permission(Permission.STAGES_APPROVE))
REOPEN = Depends(require_permission(Permission.PLANS_PUBLISH))
WORK = Depends(require_permission(Permission.COMMENTS_WRITE))  # and the service checks who the caller is to the task
ONCE = Depends(not_idempotent("If-Match names the cycle's revision, so a repeated move is refused"))
ENDS = Depends(not_idempotent("a task moves once from the state it is in, so a repeated move is refused"))

_TAG = {"ETag": {"description": "The cycle's revision, for If-Match", "schema": {"type": "string"}}}
_OK: dict[int | str, dict[str, Any]] = {200: {"headers": _TAG}}
_NO_NUL = r"^[^\x00]*$"  # PostgreSQL text holds none
_SCOPE = "^[a-z][a-z0-9_-]{0,63}$"  # as a forecast run's
_MONTH = "^20[0-9]{2}-(0[1-9]|1[0-2])$"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


UserId = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=_NO_NUL)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=_NO_NUL)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000, pattern=_NO_NUL)]


class StageIn(_Model):
    owners: list[UserId] = Field(
        min_length=1,
        max_length=MAX_OWNERS,
        description="User ids, any one of whom passes the stage: active members who may approve stages and, for the "
        "publish stage, publish plans",
    )
    due_at: AwareDatetime = Field(
        description="The deadline, with its time zone: in the future, within a year, and not before that of a stage "
        "that comes earlier"
    )

    def plan(self) -> StagePlan:
        return StagePlan(self.owners, self.due_at)


class StagesIn(_Model):
    demand: StageIn
    supply: StageIn
    pre_sop: StageIn
    executive: StageIn
    publish: StageIn


class CycleIn(_Model):
    scope: str = Field(pattern=_SCOPE, description="The scope of the plan versions it takes")
    month: str = Field(pattern=_MONTH, description="The month of the cycle, `YYYY-MM`. A scope has one cycle a month")
    stages: StagesIn


class CyclePlanIn(_Model):
    plan_version_id: UUID = Field(description="A draft of the cycle's scope, or one in review")


class ReopenIn(_Model):
    reason: Reason = Field(description="Why, for those who pass the stages again")


class TaskIn(_Model):
    stage: Stage
    title: Title
    assignee: UserId = Field(description="The user id of an active member who may comment")
    due_at: AwareDatetime | None = Field(default=None, description="In the future, within a year. None: no reminder")


class TaskChangeIn(_Model):
    title: Title | None = Field(default=None, description="Left out: as it is")
    assignee: UserId | None = Field(default=None, description="Left out: as it is")
    due_at: AwareDatetime | None = Field(default=None, description="Left out: as it is. Null: no deadline")


class SopPersonOut(_Model):
    user_id: str
    email: str | None = Field(description="Null for one who is no member any more")

    @classmethod
    def of(cls, user_id: str, people: Mapping[str, tenancy.Member]) -> SopPersonOut:
        return cls(user_id=user_id, email=people[user_id].email if user_id in people else None)


class SopStageOut(_Model):
    stage: Stage
    owners: list[SopPersonOut]
    due_at: datetime
    overdue: bool = Field(description="Whether the deadline has passed and the stage has not been, in a running cycle")
    round: int = Field(description="Grows each time the stage is reopened")
    passed_at: datetime | None
    passed_by: SopPersonOut | None


class SopTaskOut(_Model):
    id: UUID
    stage: Stage
    title: str
    assignee: SopPersonOut
    due_at: datetime | None
    status: TaskStatus = Field(description="open, done or cancelled. An open one holds the gate of its stage")
    created_at: datetime
    created_by: SopPersonOut
    ended_at: datetime | None = Field(description="When it was done or cancelled")
    ended_by: SopPersonOut | None

    @classmethod
    def of(cls, task: Task, people: Mapping[str, tenancy.Member]) -> SopTaskOut:
        return cls(
            id=task.id,
            stage=task.stage,
            title=task.title,
            assignee=SopPersonOut.of(task.assignee, people),
            due_at=task.due_at,
            status=task.status,
            created_at=task.created_at,
            created_by=SopPersonOut.of(task.created_by, people),
            ended_at=task.ended_at,
            ended_by=None if task.ended_by is None else SopPersonOut.of(task.ended_by, people),
        )


class SopStageMoveOut(_Model):
    stage: Stage
    kind: StageMoveKind
    round: int
    plan_version_id: UUID | None = Field(description="The cycle's plan then")
    reason: str | None = Field(description="Of a reopening")
    made_at: datetime
    made_by: SopPersonOut

    @classmethod
    def of(cls, move: StageMove, people: Mapping[str, tenancy.Member]) -> SopStageMoveOut:
        return cls(
            stage=move.stage,
            kind=move.kind,
            round=move.round,
            plan_version_id=move.plan_version_id,
            reason=move.reason,
            made_at=move.made_at,
            made_by=SopPersonOut.of(move.made_by, people),
        )


class SopCycleOut(_Model):
    id: UUID
    scope: str
    month: str = Field(description="`YYYY-MM`")
    status: CycleStatus = Field(description="running, published or cancelled")
    stage: Stage = Field(description="The current stage; the last one once published")
    plan_version_id: UUID | None = Field(description="Its plan. Null before it has one, and once retention deleted it")
    created_at: datetime
    created_by: SopPersonOut
    ended_at: datetime | None
    stages: list[SopStageOut] = Field(description="All five, in their order")
    tasks: list[SopTaskOut] = Field(description="The oldest first, the cancelled ones too")
    moves: list[SopStageMoveOut] = Field(description="The stages passed and reopened, the newest first: 50 at most")

    @classmethod
    def of(cls, found: Shown) -> SopCycleOut:
        cycle, people, now = found.cycle, found.people, datetime.now(UTC)
        return cls(
            id=cycle.id,
            scope=cycle.scope,
            month=f"{cycle.month:%Y-%m}",
            status=cycle.status,
            stage=cycle.stage,
            plan_version_id=cycle.plan_version_id,
            created_at=cycle.created_at,
            created_by=SopPersonOut.of(cycle.created_by, people),
            ended_at=cycle.ended_at,
            stages=[
                SopStageOut(
                    stage=one.stage,
                    owners=[SopPersonOut.of(owner, people) for owner in one.owners],
                    due_at=one.due_at,
                    overdue=cycle.overdue(one.stage, now),
                    round=one.round,
                    passed_at=one.passed_at,
                    passed_by=None if one.passed_by is None else SopPersonOut.of(one.passed_by, people),
                )
                for one in cycle.stages
            ],
            tasks=[SopTaskOut.of(task, people) for task in cycle.tasks],
            moves=[SopStageMoveOut.of(move, people) for move in found.moves],
        )


class SopCycleLineOut(_Model):
    id: UUID
    scope: str
    month: str = Field(description="`YYYY-MM`")
    status: CycleStatus
    stage: Stage = Field(description="The current stage; the last one once published")
    due_at: datetime = Field(description="The deadline of the current stage")
    overdue: bool
    plan_version_id: UUID | None
    created_at: datetime
    ended_at: datetime | None

    @classmethod
    def of(cls, one: CycleLine) -> SopCycleLineOut:
        return cls(
            id=one.id,
            scope=one.scope,
            month=f"{one.month:%Y-%m}",
            status=one.status,
            stage=one.stage,
            due_at=one.due_at,
            overdue=one.status is CycleStatus.RUNNING and datetime.now(UTC) > one.due_at,
            plan_version_id=one.plan_version_id,
            created_at=one.created_at,
            ended_at=one.ended_at,
        )


@router.post("/sop-cycles", status_code=201, response_model=SopCycleOut, dependencies=[RUN, PERSON])
@audited("sop_cycle.created")
@raises(InvalidSopCycle, UnknownSopMember, SopCycleExists)
async def create_sop_cycle(
    body: CycleIn,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
) -> Response:
    """Make the scope's cycle of a month, with the owners and the deadline of its five stages. It begins at the demand
    stage. A day before each deadline, and as it passes, the owners of a stage that was not passed get a notice."""
    month = date.fromisoformat(f"{body.month}-01")
    planned = {stage: getattr(body.stages, stage.value).plan() for stage in Stage}
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            made = await cycles.create_cycle_in(connection, identity.tenant, body.scope, month, planned, actor=actor)
            location = {"Location": f"/v1/sop-cycles/{made.cycle.id}"}
            return JSONResponse(SopCycleOut.of(made).model_dump(mode="json"), 201, location)

        return await idempotent.respond(connection, create)


@router.get("/sop-cycles", dependencies=[READ, PERSON])
@raises()
async def list_sop_cycles(
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    scope: Annotated[str | None, Query(pattern=_SCOPE, description="Only this scope's")] = None,
    status: Annotated[CycleStatus | None, Query(description="Only those in this state")] = None,
) -> CursorPage[SopCycleLineOut]:
    """The newest first."""
    found, cursor = await cycles.list_cycles(database, identity.tenant, page, scope=scope, status=status)
    return CursorPage(items=[SopCycleLineOut.of(one) for one in found], next_cursor=cursor)


@router.get("/sop-cycles/{cycle_id}", responses=_OK, dependencies=[READ, PERSON])
@raises(SopCycleNotFound)
async def read_sop_cycle(cycle_id: UUID, identity: Identity, database: Database, response: Response) -> SopCycleOut:
    """The cycle with its stages, its tasks and its newest passes and reopenings."""
    return _answer(await cycles.get_cycle(database, identity.tenant, cycle_id), response)


@router.put("/sop-cycles/{cycle_id}/stages/{stage}", responses=_OK, dependencies=[RUN, PERSON])
@audited("sop_stage.set")
@raises(SopCycleNotFound, SopCycleOver, SopStagePassed, InvalidSopCycle, UnknownSopMember)
async def set_sop_stage(
    cycle_id: UUID,
    stage: Stage,
    body: StageIn,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    response: Response,
) -> SopCycleOut:
    """Other owners or another deadline for a stage that was not passed. Another deadline is reminded of again."""
    found = await cycles.set_stage(
        database, identity.tenant, cycle_id, stage, body.plan(), expected=expected, actor=actor
    )
    return _answer(found, response)


@router.put("/sop-cycles/{cycle_id}/plan", responses=_OK, dependencies=[PLAN, PERSON])
@audited("sop_cycle.planned")
@raises(SopCycleNotFound, SopCycleOver, SopStageNotCurrent, SopPlanRefused, PlanVersionNotFound)
async def set_sop_cycle_plan(
    cycle_id: UUID,
    body: CyclePlanIn,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    response: Response,
) -> SopCycleOut:
    """Give the cycle its plan version, or another one, while demand is its current stage. A plan is in one running
    cycle at most. From then on only the cycle publishes it or sends it back to draft."""
    found = await cycles.set_plan(
        database, identity.tenant, cycle_id, body.plan_version_id, expected=expected, actor=actor
    )
    return _answer(found, response)


@router.post("/sop-cycles/{cycle_id}/stages/{stage}:complete", responses=_OK, dependencies=[APPROVE, PERSON, ONCE])
@audited("sop_stage.passed", "plan_version.published", "plan_version.superseded")
@raises(
    SopCycleNotFound,
    SopCycleOver,
    SopStageNotCurrent,
    Forbidden,
    SopTasksOpen,
    SopPlanNotReady,
    SopPlanChanged,
)
async def complete_sop_stage(
    cycle_id: UUID,
    stage: Stage,
    expected: IfMatch,
    request: Request,
    identity: Identity,
    actor: Caller,
    database: Database,
    response: Response,
) -> SopCycleOut:
    """Pass the current stage, as one of its owners. Its tasks are done or cancelled, and the cycle's plan is in review:
    after the demand stage, still as it passed that stage. The publish stage needs `plans.publish`: it publishes the
    plan, and ends the cycle."""
    found = await cycles.pass_stage(
        database,
        identity.tenant,
        cycle_id,
        stage,
        expected=expected,
        actor=actor,
        permissions=identity.permissions,
    )
    _tell(request, identity, found.cycle)
    return _answer(found, response)


@router.post("/sop-cycles/{cycle_id}/stages/{stage}:reopen", responses=_OK, dependencies=[REOPEN, PERSON, ONCE])
@audited("sop_stage.reopened", "plan_version.reopened")
@raises(SopCycleNotFound, SopCycleOver, SopStageNotPassed)
async def reopen_sop_stage(
    cycle_id: UUID,
    stage: Stage,
    body: ReopenIn,
    expected: IfMatch,
    request: Request,
    identity: Identity,
    actor: Caller,
    database: Database,
    response: Response,
) -> SopCycleOut:
    """Go back to a stage that was passed: it and those after it are passed again. Reopening demand sends the plan back
    to draft, also while the stage waits with a plan in review. Not after the publication."""
    found = await cycles.reopen_stage(
        database, identity.tenant, cycle_id, stage, body.reason, expected=expected, actor=actor
    )
    _tell(request, identity, found.cycle)
    return _answer(found, response)


@router.post("/sop-cycles/{cycle_id}:cancel", responses=_OK, dependencies=[RUN, PERSON, ONCE])
@audited("sop_cycle.cancelled")
@raises(SopCycleNotFound, SopCycleOver)
async def cancel_sop_cycle(
    cycle_id: UUID, expected: IfMatch, identity: Identity, actor: Caller, database: Database, response: Response
) -> SopCycleOut:
    """End a cycle that is not to go on. Its plan stays as it is, and is published or reopened by itself again. The
    month can have another cycle."""
    return _answer(
        await cycles.cancel_cycle(database, identity.tenant, cycle_id, expected=expected, actor=actor), response
    )


@router.post("/sop-cycles/{cycle_id}/tasks", status_code=201, response_model=SopCycleOut, dependencies=[WORK, PERSON])
@audited("sop_task.created")
@raises(
    SopCycleNotFound,
    SopCycleOver,
    SopStagePassed,
    Forbidden,
    TooManySopTasks,
    UnknownSopMember,
    InvalidSopCycle,
)
async def create_sop_task(
    cycle_id: UUID,
    body: TaskIn,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
) -> Response:
    """Assign a task of a stage that was not passed, as an owner of the stage or with `sop_templates.configure`. The
    answer is the cycle. While the task is open the stage is not passed. Its assignee is told of its deadline."""
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            found = await tasks.add_task_in(
                connection,
                identity.tenant,
                cycle_id,
                body.stage,
                TaskPlan(body.title, body.assignee, body.due_at),
                actor=actor,
                manages=_manages(identity),
            )
            return JSONResponse(SopCycleOut.of(found).model_dump(mode="json"), 201)

        return await idempotent.respond(connection, create)


@router.patch("/sop-cycles/{cycle_id}/tasks/{task_id}", responses=_OK, dependencies=[WORK, PERSON])
@audited("sop_task.changed")
@raises(
    SopCycleNotFound,
    SopTaskNotFound,
    SopCycleOver,
    SopStagePassed,
    Forbidden,
    SopTaskWrongState,
    UnknownSopMember,
    InvalidSopCycle,
)
async def change_sop_task(
    cycle_id: UUID,
    task_id: UUID,
    body: TaskChangeIn,
    identity: Identity,
    actor: Caller,
    database: Database,
    response: Response,
) -> SopCycleOut:
    """Another title, assignee or deadline for an open task, as an owner of its stage or with
    `sop_templates.configure`."""
    sent = {name: getattr(body, name) for name in body.model_fields_set}
    changes = {name: value for name, value in sent.items() if value is not None or name == "due_at"}
    found = await tasks.change_task(
        database, identity.tenant, cycle_id, task_id, changes, actor=actor, manages=_manages(identity)
    )
    return _answer(found, response)


@router.post("/sop-cycles/{cycle_id}/tasks/{task_id}:complete", responses=_OK, dependencies=[WORK, PERSON, ENDS])
@audited("sop_task.completed")
@raises(SopCycleNotFound, SopTaskNotFound, SopCycleOver, SopStagePassed, Forbidden, SopTaskWrongState)
async def complete_sop_task(
    cycle_id: UUID, task_id: UUID, identity: Identity, actor: Caller, database: Database, response: Response
) -> SopCycleOut:
    """Mark an open task done, as its assignee or an owner of its stage."""
    found = await tasks.move_task(
        database, identity.tenant, cycle_id, task_id, TaskMove.COMPLETE, actor=actor, manages=_manages(identity)
    )
    return _answer(found, response)


@router.post("/sop-cycles/{cycle_id}/tasks/{task_id}:reopen", responses=_OK, dependencies=[WORK, PERSON, ENDS])
@audited("sop_task.reopened")
@raises(SopCycleNotFound, SopTaskNotFound, SopCycleOver, SopStagePassed, Forbidden, SopTaskWrongState)
async def reopen_sop_task(
    cycle_id: UUID, task_id: UUID, identity: Identity, actor: Caller, database: Database, response: Response
) -> SopCycleOut:
    """Mark a task that was done as open again, as its assignee or an owner of its stage."""
    found = await tasks.move_task(
        database, identity.tenant, cycle_id, task_id, TaskMove.REOPEN, actor=actor, manages=_manages(identity)
    )
    return _answer(found, response)


@router.post("/sop-cycles/{cycle_id}/tasks/{task_id}:cancel", responses=_OK, dependencies=[WORK, PERSON, ENDS])
@audited("sop_task.cancelled")
@raises(SopCycleNotFound, SopTaskNotFound, SopCycleOver, SopStagePassed, Forbidden, SopTaskWrongState)
async def cancel_sop_task(
    cycle_id: UUID, task_id: UUID, identity: Identity, actor: Caller, database: Database, response: Response
) -> SopCycleOut:
    """Cancel a task, as an owner of its stage or with `sop_templates.configure`. It never comes back."""
    found = await tasks.move_task(
        database, identity.tenant, cycle_id, task_id, TaskMove.CANCEL, actor=actor, manages=_manages(identity)
    )
    return _answer(found, response)


def _manages(identity: RequestIdentity) -> bool:
    return Permission.SOP_TEMPLATES_CONFIGURE in identity.permissions


def _tell(request: Request, identity: RequestIdentity, cycle: Cycle) -> None:
    """Those who have the plan open see it move."""
    if cycle.plan_version_id is not None:
        tell_plan(request, identity.tenant, cycle.plan_version_id)


def _answer(found: Shown, response: Response) -> SopCycleOut:
    response.headers["ETag"] = quoted(found.cycle.tag)
    return SopCycleOut.of(found)
