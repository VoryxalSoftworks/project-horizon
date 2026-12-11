"""Errors of the HTTP conventions themselves. Their codes are part of the API like any other (09 §3.3)."""

from __future__ import annotations

from horizon.core.errors import HorizonError


class ValidationFailed(HorizonError):
    """The request does not match the endpoint's schema. The problem lists where and why, never the values."""

    code = "validation_failed"
    status = 422
    title = "Request validation failed"


class NotFound(HorizonError):
    code = "not_found"
    status = 404
    title = "Not found"


class MethodNotAllowed(HorizonError):
    code = "method_not_allowed"
    status = 405
    title = "Method not allowed"


class RequestRejected(HorizonError):
    """A framework error the conventions do not map to a more specific code; it keeps the framework's status."""

    code = "request_rejected"
    status = 400
    title = "Request rejected"


class Unauthenticated(HorizonError):
    code = "unauthenticated"
    status = 401
    title = "Authentication required"


class InvalidCursor(HorizonError):
    """A cursor that was tampered with, is malformed, or belongs to another query (other filter or order)."""

    code = "invalid_cursor"
    status = 400
    title = "Invalid cursor"


class InvalidIdempotencyKey(HorizonError):
    code = "invalid_idempotency_key"
    status = 400
    title = "Invalid Idempotency-Key"


class IdempotencyKeyReused(HorizonError):
    """The key was used, within 24 hours, for a request with another method, path or body."""

    code = "idempotency_key_reused"
    status = 422
    title = "Idempotency-Key reused with another request"


class IdempotencyKeyInUse(HorizonError):
    """A request with this key is still running (or ended without a response to replay): retry later."""

    code = "idempotency_key_in_use"
    status = 409
    title = "Idempotency-Key in use"


class IdempotentResponseTooLarge(HorizonError):
    """A create answered with more than an idempotent response may store: a fault of the endpoint."""

    code = "idempotent_response_too_large"
    status = 500
    title = "Internal error"


class RateLimited(HorizonError):
    code = "rate_limited"
    status = 429
    title = "Too many requests"

    def __init__(self, message: str, *, retry_after: int, headers: dict[str, str]) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.headers = headers
