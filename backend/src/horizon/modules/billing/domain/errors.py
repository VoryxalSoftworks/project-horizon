"""Typed errors of the billing module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class BillingError(HorizonError):
    """Base of every billing error; subclasses set a stable `code`."""

    code = "billing_error"
    status = 400
    title = "Billing request rejected"
