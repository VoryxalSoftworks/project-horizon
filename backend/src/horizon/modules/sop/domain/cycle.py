"""An S&OP cycle (05-planning-engine §7): five stages that pass in their order, each with its owners, a deadline and
tasks. What a stage's gate asks for is here; who may pass it, and what happens to the plan, is in the application."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from horizon.modules.sop.domain.errors import (
    InvalidSopCycle,
    SopCycleOver,
    SopStageNotCurrent,
    SopStageNotPassed,
    SopStagePassed,
    SopTaskNotFound,
    SopTasksOpen,
    SopTaskWrongState,
    TooManySopTasks,
)

MAX_OWNERS = 10
MAX_TASKS = 50  # of a stage, the cancelled ones too
FURTHEST = timedelta(days=366)  # a deadline is within a year: later is a mistake


class Stage(StrEnum):
    """In their order."""

    DEMAND = "demand"
    SUPPLY = "supply"
    PRE_SOP = "pre_sop"
    EXECUTIVE = "executive"
    PUBLISH = "publish"

    @property
    def place(self) -> int:
        return STAGES.index(self)


STAGES = tuple(Stage)


class CycleStatus(StrEnum):
    RUNNING = "running"
    PUBLISHED = "published"  # its last stage published the plan
    CANCELLED = "cancelled"


class TaskStatus(StrEnum):
    OPEN = "open"
    DONE = "done"
    CANCELLED = "cancelled"


class TaskMove(StrEnum):
    COMPLETE = "complete"
    REOPEN = "reopen"
    CANCEL = "cancel"


_TASK_MOVES = {
    TaskMove.COMPLETE: ((TaskStatus.OPEN,), TaskStatus.DONE),
    TaskMove.REOPEN: ((TaskStatus.DONE,), TaskStatus.OPEN),
    TaskMove.CANCEL: ((TaskStatus.OPEN, TaskStatus.DONE), TaskStatus.CANCELLED),
}


@dataclass(frozen=True, slots=True)
class StageState:
    stage: Stage
    due_at: datetime
    round: int  # grows each time the stage is reopened
    owners: tuple[str, ...]
    passed_at: datetime | None
    passed_by: str | None


@dataclass(frozen=True, slots=True)
class Task:
    id: UUID
    stage: Stage
    title: str
    assignee: str
    due_at: datetime | None
    status: TaskStatus
    created_at: datetime
    created_by: str
    ended_at: datetime | None  # done or cancelled
    ended_by: str | None

    def after(self, move: TaskMove) -> TaskStatus:
        starts, to = _TASK_MOVES[move]
        if self.status not in starts:
            raise SopTaskWrongState(f"the task is {self.status.value}")
        return to


class StageMoveKind(StrEnum):
    PASSED = "passed"
    REOPENED = "reopened"


@dataclass(frozen=True, slots=True)
class StageMove:
    """A stage that was passed or reopened. Never changed."""

    stage: Stage
    kind: StageMoveKind
    round: int
    plan_version_id: UUID | None
    plan_revision: int | None
    reason: str | None  # of a reopening
    made_at: datetime
    made_by: str


@dataclass(frozen=True, slots=True)
class Cycle:
    id: UUID
    scope: str
    month: date  # its first day
    status: CycleStatus
    stage: Stage  # the current one; the last once published
    revision: int  # grows with every change of the cycle, its stages and its tasks
    plan_version_id: UUID | None
    plan_revision: int | None  # the plan's, as it passed the demand stage
    created_at: datetime
    created_by: str
    ended_at: datetime | None
    stages: tuple[StageState, ...]  # all five, in their order
    tasks: tuple[Task, ...]

    @property
    def tag(self) -> str:
        """The cycle as an `ETag`, without quotes."""
        return str(self.revision)

    def state(self, stage: Stage) -> StageState:
        return self.stages[stage.place]

    def passed(self, stage: Stage) -> bool:
        return self.state(stage).passed_at is not None

    def overdue(self, stage: Stage, now: datetime) -> bool:
        return self.status is CycleStatus.RUNNING and not self.passed(stage) and now > self.state(stage).due_at

    def check_running(self) -> None:
        if self.status is not CycleStatus.RUNNING:
            raise SopCycleOver(f"the cycle is {self.status.value}")

    def check_open(self, stage: Stage) -> None:
        """Whether the stage's owners, deadline and tasks may change."""
        self.check_running()
        if self.passed(stage):
            raise SopStagePassed(f"the stage {stage.value} was passed: reopen it first")

    def check_turn(self, stage: Stage) -> None:
        self.check_running()
        if stage is not self.stage:
            raise SopStageNotCurrent(f"the current stage is {self.stage.value}")

    def check_gate(self, stage: Stage) -> None:
        """What every gate asks for. The plan's part is the application's."""
        self.check_turn(stage)
        still_open = sum(task.stage is stage and task.status is TaskStatus.OPEN for task in self.tasks)
        if still_open:
            raise SopTasksOpen(f"{still_open} tasks of the stage are open: each is done or cancelled first")

    def reopened(self, stage: Stage, *, plan_in_review: bool) -> tuple[Stage, ...]:
        """The stages that are passed again when `stage` is reopened: itself and the passed ones after it. The demand
        stage can be reopened before it was passed, when its plan is in review already."""
        self.check_running()
        again = tuple(one for one in STAGES[stage.place :] if self.passed(one))
        if again:
            return again
        if stage is Stage.DEMAND and plan_in_review:
            return (stage,)
        raise SopStageNotPassed(f"the stage {stage.value} was not passed")

    def task(self, task_id: UUID) -> Task:
        found = next((task for task in self.tasks if task.id == task_id), None)
        if found is None:
            raise SopTaskNotFound("no such task in the cycle")
        return found

    def check_room(self, stage: Stage) -> None:
        if sum(task.stage is stage for task in self.tasks) >= MAX_TASKS:
            raise TooManySopTasks(f"a stage has at most {MAX_TASKS} tasks, the cancelled ones too")


def check_owners(user_ids: Sequence[str]) -> tuple[str, ...]:
    """Each one once, in one order. Raises InvalidSopCycle."""
    owners = tuple(sorted(set(user_ids)))
    if not 1 <= len(owners) <= MAX_OWNERS:
        raise InvalidSopCycle(f"a stage has 1 to {MAX_OWNERS} owners")
    return owners


def check_deadline(due_at: datetime, now: datetime) -> None:
    """Raises InvalidSopCycle."""
    if not now < due_at <= now + FURTHEST:
        raise InvalidSopCycle("a deadline is in the future, within a year")


def check_order(deadlines: Sequence[datetime]) -> None:
    """Those of the stages still to pass, in the order of the stages. Raises InvalidSopCycle."""
    if any(later < earlier for earlier, later in zip(deadlines, deadlines[1:], strict=False)):
        raise InvalidSopCycle("no stage has a deadline before that of a stage it follows")
