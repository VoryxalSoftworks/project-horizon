"""Typed errors of the copilot module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class CopilotError(HorizonError):
    """Base of every copilot error; subclasses set a stable `code`."""

    code = "copilot_error"
    status = 400
    title = "Copilot request rejected"


class InvalidMetricQuery(CopilotError):
    """A metric query names what the semantic model or the data does not have, or combines what does not go together."""

    code = "invalid_metric_query"
    status = 422
    title = "Invalid metric query"


class MetricQueryTooLarge(CopilotError):
    """Answering would read more than one query may. The same query meets the limit again."""

    code = "metric_query_too_large"
    status = 422
    title = "Metric query reads too much"
