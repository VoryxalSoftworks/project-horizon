"""Typed errors of the sop module. Raise them instead of returning error codes."""

from __future__ import annotations

from horizon.core.errors import HorizonError


class SopError(HorizonError):
    """Base of every sop error; subclasses set a stable `code`."""

    code = "sop_error"
    status = 400
    title = "S&OP request rejected"


class SopCycleNotFound(SopError):
    """No such cycle for the tenant: never another tenant's."""

    code = "sop_cycle_not_found"
    status = 404
    title = "S&OP cycle not found"


class SopTaskNotFound(SopError):
    """No such task in the cycle."""

    code = "sop_task_not_found"
    status = 404
    title = "Task not found"


class SopCycleExists(SopError):
    """The scope has a cycle of that month, which was not cancelled."""

    code = "sop_cycle_exists"
    status = 409
    title = "The month has a cycle already"


class SopCycleOver(SopError):
    """The cycle was published or cancelled: nothing of it changes any more."""

    code = "sop_cycle_over"
    status = 409
    title = "The S&OP cycle is over"


class SopStageNotCurrent(SopError):
    """The stages pass in their order, one at a time."""

    code = "sop_stage_not_current"
    status = 409
    title = "It is not this stage's turn"


class SopStagePassed(SopError):
    """The stage was passed. Its owners, deadline and tasks change only after it is reopened."""

    code = "sop_stage_passed"
    status = 409
    title = "The stage was passed"


class SopStageNotPassed(SopError):
    """There is nothing to reopen."""

    code = "sop_stage_not_passed"
    status = 409
    title = "The stage was not passed"


class SopTasksOpen(SopError):
    """The gate asks for each task of the stage to be done or cancelled."""

    code = "sop_tasks_open"
    status = 409
    title = "The stage has open tasks"


class SopPlanNotReady(SopError):
    """The gate asks for a plan version in review."""

    code = "sop_plan_not_ready"
    status = 409
    title = "The cycle's plan is not in review"


class SopPlanChanged(SopError):
    """The plan is no longer what passed the demand stage: reopen that stage."""

    code = "sop_plan_changed"
    status = 409
    title = "The cycle's plan has changed"


class SopPlanRefused(SopError):
    """The plan version is of another scope, was published, or is in another running cycle."""

    code = "sop_plan_refused"
    status = 409
    title = "The cycle cannot take this plan"


class SopTaskWrongState(SopError):
    """The task is not in the state that the change starts from."""

    code = "sop_task_wrong_state"
    status = 409
    title = "The task is in another state"


class TooManySopTasks(SopError):
    code = "too_many_sop_tasks"
    status = 409
    title = "The stage has too many tasks"


class InvalidSopCycle(SopError):
    """Stages, owners or deadlines that a cycle cannot have."""

    code = "invalid_sop_cycle"
    status = 422
    title = "Invalid S&OP cycle"


class UnknownSopMember(SopError):
    """An owner or assignee is no active member of the tenant who may do the work."""

    code = "unknown_sop_member"
    status = 422
    title = "Unknown member"
