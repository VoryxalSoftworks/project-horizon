"""Typed errors of the forecasting module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class ForecastingError(HorizonError):
    """Base of every forecasting error; subclasses set a stable `code`."""

    code = "forecasting_error"
    status = 400
    title = "Forecasting request rejected"


class RunInputsChanged(ForecastingError):
    """A run has results already, made from other inputs. A run's results never change: use a new run."""

    code = "run_inputs_changed"
    status = 409
    title = "Forecast run inputs changed"
