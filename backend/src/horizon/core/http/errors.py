"""Errors of the HTTP conventions themselves. Their codes are part of the API like any other (09 §3.3)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from horizon.core.errors import HorizonError, RetryLater

Additions = Mapping[type[HorizonError], Mapping[str, Any]]


def raises[F: Callable[..., object]](*errors: type[HorizonError], adds: Additions | None = None) -> Callable[[F], F]:
    """Mark a route, or a dependency of routes, with the errors it answers; the API contract declares them
    (horizon.core.http.contract). A route that answers none of its own says so with `raises()`. `adds`, of a
    route and not of a dependency, has the members that an error adds to its problem (`extra` of `problem`), each with
    its type."""

    if not all(isinstance(error, type) and issubclass(error, HorizonError) for error in errors):
        raise TypeError("raises takes HorizonError subclasses")
    additions = dict(adds or {})
    if not additions.keys() <= set(errors):
        raise TypeError("adds names an error that raises does not declare")

    def mark(function: F) -> F:
        function.__horizon_raises__ = tuple(errors)  # type: ignore[attr-defined]
        function.__horizon_adds__ = additions  # type: ignore[attr-defined]
        return function

    return mark


def declared_errors(function: object) -> tuple[type[HorizonError], ...] | None:
    """The errors `function` is marked with, () for `raises()`, None without a mark."""
    marked: tuple[type[HorizonError], ...] | None = getattr(function, "__horizon_raises__", None)
    return marked


def declared_additions(function: object) -> Additions:
    """What the errors of `function` add to their problems."""
    additions: Additions = getattr(function, "__horizon_adds__", {})
    return additions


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


class NotImplementedHere(HorizonError):
    """A part of SCIM that Horizon does not have (`horizon.core.http.scim`). Not a fault: it answers with its title."""

    code = "not_supported"
    status = 501
    title = "Not supported"


class RequestRejected(HorizonError):
    """A framework error the conventions do not map to a more specific code; it keeps the framework's status."""

    code = "request_rejected"
    status = 400
    title = "Request rejected"


class Unauthenticated(HorizonError):
    """No access token, or one that is not accepted. `challenge` is the `WWW-Authenticate` value (RFC 6750 §3)."""

    code = "unauthenticated"
    status = 401
    title = "Authentication required"

    def __init__(self, detail: str = "", *, challenge: str = "Bearer") -> None:
        super().__init__(detail)
        self.challenge = challenge


class Forbidden(HorizonError):
    """The caller is known but its roles do not allow this action (08 §3). Says which action, never who may."""

    code = "forbidden"
    status = 403
    title = "Forbidden"


class WorkflowsUnavailable(HorizonError):
    """The API cannot start background work here: Temporal or the tenant grant key is not configured."""

    code = "workflows_unavailable"
    status = 503
    title = "Background work unavailable"


class IdentityUnavailable(HorizonError):
    """The identity provider's keys could not be fetched, so no token can be verified; not the caller's fault."""

    code = "identity_unavailable"
    status = 503
    title = "Identity provider unavailable"


class RequestTooLarge(HorizonError):
    """The request body is over the API's limit. Files never come through the API: they go to the lake by URL."""

    code = "request_too_large"
    status = 413
    title = "Request body too large"


class PreconditionRequired(HorizonError):
    """A change to a mutable resource without `If-Match`: it could overwrite a change the caller never saw."""

    code = "precondition_required"
    status = 428
    title = "If-Match required"


class PreconditionFailed(HorizonError):
    """The resource is no longer the version that `If-Match` names: read it again and repeat the change."""

    code = "precondition_failed"
    status = 412
    title = "Resource changed meanwhile"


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


class RateLimited(RetryLater):
    code = "rate_limited"
    status = 429
    title = "Too many requests"

    def __init__(self, message: str, *, retry_after: int, headers: dict[str, str]) -> None:
        super().__init__(message, retry_after=retry_after)
        self.headers = headers


class ServingUnavailable(HorizonError):
    """The API has no serving store (ClickHouse) configured, so it cannot read projections here."""

    code = "serving_unavailable"
    status = 503
    title = "Serving store unavailable"


class ServingBusy(HorizonError):
    """The serving store did not answer a read this time (busy, a tenant's concurrent-query cap, a timeout): the
    same read may work a moment later."""

    code = "serving_busy"
    status = 503
    title = "Serving store busy"
    retry_in = 1
