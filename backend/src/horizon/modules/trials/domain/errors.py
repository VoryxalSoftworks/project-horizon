"""Typed errors of the trials module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class TrialsError(HorizonError):
    """Base of every trials error; subclasses set a stable `code`."""

    code = "trials_error"
    status = 400
    title = "Trial request rejected"


class SampleDataRefused(TrialsError):
    """The tenant may not have the sample data: it has data of its own, or it is not active."""

    code = "sample_data_refused"
    status = 409
    title = "Sample data refused"


class SampleLoadFailed(TrialsError):
    """A step of the load ended badly. The scheduler tries it again, ever later, and alerts a person."""

    code = "sample_load_failed"
    status = 500
    title = "Sample load failed"
