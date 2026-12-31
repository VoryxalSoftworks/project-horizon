"""Typed errors of the forecasting module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class ForecastingError(HorizonError):
    """Base of every forecasting error; subclasses set a stable `code`."""

    code = "forecasting_error"
    status = 400
    title = "Forecasting request rejected"


class InvalidRunRequest(ForecastingError):
    """The settings of a run asked for through the API cannot make a run."""

    code = "invalid_run_request"
    status = 422
    title = "Invalid forecast run request"


class HistoryTooShort(ForecastingError):
    """The history a run may use does not hold its backtest, or has no recorded period."""

    code = "history_too_short"
    status = 422
    title = "Not enough history for a forecast run"


class TooManySeries(ForecastingError):
    """The snapshot has more series than one run may have (`RunCaps`): the run is refused before it computes."""

    code = "too_many_series"
    status = 422
    title = "Too many series for a forecast run"


class RunLimitReached(ForecastingError):
    """The tenant has as many runs that did not end as it may have at once (`RunCaps`)."""

    code = "run_limit_reached"
    status = 409
    title = "Forecast run limit reached"


class ModelWeightsUnavailable(ForecastingError):
    """A run names a pretrained model whose pinned weights the lake does not have, or has other bytes for."""

    code = "model_weights_unavailable"
    status = 503
    title = "Model weights unavailable"


class RunInputsChanged(ForecastingError):
    """A run has results already, made from other inputs. A run's results never change: use a new run."""

    code = "run_inputs_changed"
    status = 409
    title = "Forecast run inputs changed"


class RunNotPublished(ForecastingError):
    """A plan can be built only on its scope's published run."""

    code = "run_not_published"
    status = 409
    title = "Forecast run is not the published one"


class InvalidEvent(ForecastingError):
    """A tenant event breaks a rule: its kind, name, dates or locations."""

    code = "invalid_event"
    status = 422
    title = "Invalid event"


class UnknownLocations(ForecastingError):
    """An event names locations that master data does not have."""

    code = "unknown_locations"
    status = 422
    title = "Unknown locations"


class TooManyEvents(ForecastingError):
    """The tenant has as many active events as it may."""

    code = "too_many_events"
    status = 409
    title = "Too many events"


class EventNotFound(ForecastingError):
    """No such event for the tenant: never another tenant's."""

    code = "event_not_found"
    status = 404
    title = "Event not found"
