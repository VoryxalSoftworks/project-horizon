"""The stages of an S&OP cycle, their gates and deadlines (issue #45), without a database."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from horizon.core.deadlines import Phase, event_id, first_look, look
from horizon.modules.sop.domain.cycle import (
    MAX_TASKS,
    STAGES,
    Cycle,
    CycleStatus,
    Stage,
    StageState,
    Task,
    TaskMove,
    TaskStatus,
    check_deadline,
    check_order,
    check_owners,
)
from horizon.modules.sop.domain.errors import (
    InvalidSopCycle,
    SopCycleOver,
    SopStageNotCurrent,
    SopStageNotPassed,
    SopStagePassed,
    SopTasksOpen,
    SopTaskWrongState,
    TooManySopTasks,
)

NOW = datetime(2027, 3, 1, 12, tzinfo=UTC)
DAY = timedelta(days=1)


def cycle(at: Stage = Stage.DEMAND, *tasks: Task, status: CycleStatus = CycleStatus.RUNNING) -> Cycle:
    """A cycle whose stages before `at` were passed."""
    states = tuple(
        StageState(one, NOW + (one.place + 1) * DAY, 1, ("ana",), NOW if one.place < at.place else None, None)
        for one in STAGES
    )
    of = UUID(int=1)
    return Cycle(of, "default", date(2027, 3, 1), status, at, 1, None, None, NOW, "u", None, states, tasks)


def task(stage: Stage, status: TaskStatus = TaskStatus.OPEN) -> Task:
    return Task(uuid4(), stage, "Check the promotions", "bia", None, status, NOW, "ana", None, None)


def test_stages_pass_in_order_and_only_the_current_one() -> None:
    assert [one.value for one in STAGES] == ["demand", "supply", "pre_sop", "executive", "publish"]
    for current in STAGES:
        for stage in STAGES:
            if stage is current:
                cycle(current).check_gate(stage)
            else:
                with pytest.raises(SopStageNotCurrent):
                    cycle(current).check_gate(stage)
    for over in (CycleStatus.PUBLISHED, CycleStatus.CANCELLED):
        with pytest.raises(SopCycleOver):
            cycle(status=over).check_gate(Stage.DEMAND)


def test_only_the_open_tasks_of_the_stage_hold_its_gate() -> None:
    ended = (task(Stage.DEMAND, TaskStatus.DONE), task(Stage.DEMAND, TaskStatus.CANCELLED))
    cycle(Stage.DEMAND, *ended, task(Stage.SUPPLY)).check_gate(Stage.DEMAND)
    with pytest.raises(SopTasksOpen):
        cycle(Stage.DEMAND, *ended, task(Stage.DEMAND)).check_gate(Stage.DEMAND)


def test_reopening_a_stage_reopens_the_later_ones() -> None:
    at = cycle(Stage.EXECUTIVE)
    assert at.reopened(Stage.SUPPLY, plan_in_review=True) == (Stage.SUPPLY, Stage.PRE_SOP)
    assert at.reopened(Stage.DEMAND, plan_in_review=True) == (Stage.DEMAND, Stage.SUPPLY, Stage.PRE_SOP)
    for never in (Stage.EXECUTIVE, Stage.PUBLISH):
        with pytest.raises(SopStageNotPassed):
            at.reopened(never, plan_in_review=True)


def test_the_demand_stage_sends_back_a_plan_that_waits_for_it() -> None:
    assert cycle().reopened(Stage.DEMAND, plan_in_review=True) == (Stage.DEMAND,)
    with pytest.raises(SopStageNotPassed):
        cycle().reopened(Stage.DEMAND, plan_in_review=False)


def test_a_stage_that_was_passed_does_not_change() -> None:
    at = cycle(Stage.SUPPLY)
    at.check_open(Stage.SUPPLY)
    at.check_open(Stage.PUBLISH)
    with pytest.raises(SopStagePassed):
        at.check_open(Stage.DEMAND)


def test_deadlines_follow_the_order_of_the_stages() -> None:
    check_order([NOW, NOW, NOW + DAY])
    with pytest.raises(InvalidSopCycle):
        check_order([NOW + DAY, NOW, NOW + 2 * DAY])


@pytest.mark.parametrize("due_at", [NOW, NOW - DAY, NOW + timedelta(days=367)])
def test_a_deadline_is_in_the_future_within_a_year(due_at: datetime) -> None:
    check_deadline(NOW + DAY, NOW)
    with pytest.raises(InvalidSopCycle):
        check_deadline(due_at, NOW)


def test_a_stage_has_one_to_ten_owners_each_once() -> None:
    assert check_owners(["bia", "ana", "bia"]) == ("ana", "bia")
    for wrong in ([], [f"u{n}" for n in range(11)]):
        with pytest.raises(InvalidSopCycle):
            check_owners(wrong)


def test_a_task_moves_between_its_states() -> None:
    open_, done, gone = (task(Stage.DEMAND, status) for status in TaskStatus)
    assert open_.after(TaskMove.COMPLETE) is TaskStatus.DONE
    assert done.after(TaskMove.REOPEN) is TaskStatus.OPEN
    assert open_.after(TaskMove.CANCEL) is done.after(TaskMove.CANCEL) is TaskStatus.CANCELLED
    refused = [(done, TaskMove.COMPLETE), (open_, TaskMove.REOPEN), *((gone, move) for move in TaskMove)]
    for one, move in refused:
        with pytest.raises(SopTaskWrongState):
            one.after(move)


def test_a_stage_has_room_for_so_many_tasks() -> None:
    full = cycle(Stage.DEMAND, *(task(Stage.DEMAND) for _ in range(MAX_TASKS)))
    full.check_room(Stage.SUPPLY)
    with pytest.raises(TooManySopTasks):
        full.check_room(Stage.DEMAND)


def test_a_stage_is_overdue_until_it_is_passed() -> None:
    late = NOW + 10 * DAY
    assert cycle(Stage.SUPPLY).overdue(Stage.SUPPLY, late)
    assert not cycle(Stage.SUPPLY).overdue(Stage.DEMAND, late)
    assert not cycle().overdue(Stage.DEMAND, NOW)
    assert not replace(cycle(), status=CycleStatus.CANCELLED).overdue(Stage.DEMAND, late)


def test_a_deadline_is_looked_at_a_day_before_and_as_it_passes() -> None:
    due = NOW + 3 * DAY
    assert first_look(due, NOW) == due - DAY
    assert first_look(NOW + DAY / 2, NOW) == NOW + DAY / 2  # less than a day is left
    assert look(due, NOW) == (None, due - DAY)
    assert look(due, due - DAY) == (Phase.SOON, due)
    assert look(due, due) == look(due, due + 5 * DAY) == (Phase.PASSED, None)


def test_a_reminder_has_one_event_for_each_phase_round_and_deadline() -> None:
    first = event_id("stage:x", 1, NOW, Phase.SOON)
    assert event_id("stage:x", 1, NOW, Phase.SOON) == first
    others = {
        event_id("stage:x", 1, NOW, Phase.PASSED),
        event_id("stage:x", 2, NOW, Phase.SOON),
        event_id("stage:x", 1, NOW + DAY, Phase.SOON),
        event_id("stage:y", 1, NOW, Phase.SOON),
    }
    assert len(others | {first}) == 5
