"""Base of Horizon's typed errors.

Modules raise subclasses from `domain/errors.py` instead of returning error codes. Each subclass names a stable
`code`, the HTTP `status` it answers with and a short `title`; `horizon.core.http.problems` turns them into
Problem Details (09-api-design §3.3). A code is part of the API: it is never renamed or reused, and 09 §3.3 lists
every one (a test compares the two).
"""

from __future__ import annotations

from typing import ClassVar


class HorizonError(Exception):
    """A failure the caller can act on. Messages never contain business values or personal data.

    A 5xx error is a fault of the service, not of the request: its message stays in the logs and the response
    carries only its title.
    """

    code: ClassVar[str] = "internal_error"
    status: ClassVar[int] = 500
    title: ClassVar[str] = "Internal error"
    # Seconds after which the same request may work: a transient refusal, answered with `Retry-After` and logged
    # as a warning without its traceback (under load such refusals are many, and expected).
    retry_in: ClassVar[int | None] = None
    # SCIM's own name for the refusal (RFC 7644 §3.12), for the errors that its routes raise.
    scim_type: str | None = None


class RetryLater(HorizonError):
    """A refusal that passes: the response says when to ask again (`Retry-After`, in seconds)."""

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = max(1, retry_after)
