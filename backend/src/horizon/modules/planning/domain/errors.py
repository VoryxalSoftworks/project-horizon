"""Typed errors of the planning module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError, RetryLater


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
