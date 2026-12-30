"""Typed errors of the planning module. Raise them instead of returning error codes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from horizon.core.errors import HorizonError, RetryLater

if TYPE_CHECKING:
    from horizon.modules.planning.domain.edits import Edit


class PlanningError(HorizonError):
    """Base of every planning error; subclasses set a stable `code`."""

    code = "planning_error"
    status = 400
    title = "Planning request rejected"


class PlanVersionNotFound(PlanningError):
    """No such plan version for the tenant: never another tenant's."""

    code = "plan_version_not_found"
    status = 404
    title = "Plan version not found"


class PlanInSopCycle(PlanningError):
    """The plan is in a running S&OP cycle: its stages publish it and send it back, and no other request does."""

    code = "plan_in_sop_cycle"
    status = 409
    title = "Plan is in an S&OP cycle"


class PlanVersionWrongState(PlanningError):
    """The lifecycle has no such move from the version's state."""

    code = "plan_version_wrong_state"
    status = 409
    title = "Plan version is in another state"


class InvalidGridQuery(PlanningError):
    """The grid was asked for levels, rows, filters or periods that the plan version does not have."""

    code = "invalid_grid_query"
    status = 422
    title = "Invalid grid query"


class DemandTypeRequired(PlanningError):
    """The plan's run has series of several demand types, which are never added, and the request names none."""

    code = "demand_type_required"
    status = 422
    title = "Demand type required"


class GridLoadFailed(RetryLater, PlanningError):
    """What the grid reads could not be loaded for this plan version, for a reason that asking again does not change.
    It is tried again after a while."""

    code = "grid_load_failed"
    status = 409
    title = "The grid could not be prepared"


class GridNotReady(RetryLater, PlanningError):
    """What the grid reads is still being loaded for this plan version; the load has been asked for."""

    code = "grid_not_ready"
    status = 409
    title = "The grid is being prepared"


class InvalidAdjustment(PlanningError):
    """The edit asks for something the plan version cannot take: a scope, periods or a value out of its range."""

    code = "invalid_adjustment"
    status = 422
    title = "Invalid adjustment"


class NothingToSpread(PlanningError):
    """Every series of the edit's scope is at zero, in the plan and in its forecast, or there is none: no proportions
    to spread a total by."""

    code = "nothing_to_spread"
    status = 422
    title = "Nothing to spread the edit over"


class ScopeLocked(PlanningError):
    """Every cell of the edit's scope is locked, and no edit changes a locked cell, whoever makes it."""

    code = "scope_locked"
    status = 409
    title = "The scope is locked"


class LocksExceedTotal(PlanningError):
    """The locked cells of the scope have more than the total asked: what is not locked cannot go below zero."""

    code = "locks_exceed_total"
    status = 409
    title = "The locked cells have more than this total"

    def __init__(self, message: str, *, locked: float) -> None:
        super().__init__(message)
        self.locked = locked  # what they have: the lowest total possible


class TooManyLocks(PlanningError):
    """The plan version has as many locks in force as it can have, or they name too many codes."""

    code = "too_many_locks"
    status = 409
    title = "Too many locks"


class PeriodsGone(PlanningError):
    """An edit of an earlier version whose periods the new version's run does not have, or not all of them where the
    edit is an amount: put on fewer periods, it would raise them more than its author asked."""

    code = "periods_gone"
    status = 422
    title = "The plan no longer has these periods"


class RunOfAnotherScope(PlanningError):
    """A version is made from an earlier one on a run of the same scope only."""

    code = "run_of_another_scope"
    status = 422
    title = "The forecast run is of another scope"


class AdjustmentStale(PlanningError):
    """Edits that the author had not seen changed the same scope: a total is not set over them (ADR-0018)."""

    code = "adjustment_stale"
    status = 409
    title = "The plan changed since"

    def __init__(self, message: str, *, current: float, seq: int, edits: Sequence[Edit]) -> None:
        super().__init__(message)
        self.current = current  # what the scope adds up to after the edits up to `seq`
        self.seq = seq
        self.edits = tuple(edits)


class AdjustmentNotFound(PlanningError):
    """No such edit of the plan version."""

    code = "adjustment_not_found"
    status = 404
    title = "Edit not found"


class AdjustmentBuiltOn(PlanningError):
    """Later edits changed the same scope and stand on this one, or locked it: they are undone, or unlocked, first,
    the newest first."""

    code = "adjustment_built_on"
    status = 409
    title = "Later edits stand on this one"

    def __init__(self, message: str, *, edits: Sequence[Edit]) -> None:
        super().__init__(message)
        self.edits = tuple(edits)


class AdjustmentsPending(RetryLater, PlanningError):
    """Edits of the version are still being applied: nobody reviews half of one, or undoes it. Or an unlock is, of cells
    that an edit needs."""

    code = "adjustments_pending"
    status = 409
    title = "Edits are still being applied"


class CommentNotFound(PlanningError):
    """No such comment of the plan version, or it was deleted."""

    code = "comment_not_found"
    status = 404
    title = "Comment not found"


class InvalidComment(PlanningError):
    """The comment has no text, or too much, is on nothing or on two things, or names people in no place of it."""

    code = "invalid_comment"
    status = 422
    title = "Invalid comment"


class UnknownMention(PlanningError):
    """Somebody who is mentioned is no active member of the tenant who may see the plan. Whether they are somebody
    elsewhere is not said."""

    code = "unknown_mention"
    status = 422
    title = "Nobody to mention"


class TooManyComments(PlanningError):
    """The plan version, or the comment that this one replies to, has as many as it can have."""

    code = "too_many_comments"
    status = 409
    title = "Too many comments"


class DemandReviewNotFound(PlanningError):
    """The plan version has no demand review."""

    code = "demand_review_not_found"
    status = 404
    title = "Demand review not found"


class InvalidDemandReview(PlanningError):
    """The review has no owner, or too many, or its deadline is past or too far away."""

    code = "invalid_demand_review"
    status = 422
    title = "Invalid demand review"


class UnknownReviewOwner(PlanningError):
    """Somebody named as an owner is no active member of the tenant who may approve stages. Whether they are somebody
    elsewhere is not said."""

    code = "unknown_review_owner"
    status = 422
    title = "Nobody to own the review"


class DemandReviewStale(PlanningError):
    """The plan was edited after the numbers that the owner signs off."""

    code = "demand_review_stale"
    status = 409
    title = "The plan changed since it was read"


class DemandReviewOpen(PlanningError):
    """The plan has a demand review: it goes to review when the last owner signs off, and not before."""

    code = "demand_review_open"
    status = 409
    title = "The demand review is not signed off"
