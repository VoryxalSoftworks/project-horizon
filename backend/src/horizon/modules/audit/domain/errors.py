"""Typed errors of the audit module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class AuditError(HorizonError):
    """Base of every audit error; subclasses set a stable `code`."""

    code = "audit_error"
    status = 400
    title = "Audit request rejected"
