"""Errors as RFC 9457 Problem Details (09-api-design §3.3).

Every error response of the API is `application/problem+json`:
`{type, title, status, detail, instance, code, correlation_id}`, plus `errors` for a validation failure. `code`
is the `HorizonError` code, stable for clients to branch on; `type` is its documentation URL; `correlation_id`
is the request id (`X-Request-ID`), which the logs and traces carry too.

The routes of SCIM answer in SCIM's own shape instead (`horizon.core.http.scim`).

Nothing a caller sent is echoed: a validation failure names the field path and the error type, never the
value, and a 5xx answers with its title only, so a fault's message stays in the logs.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from horizon.core.errors import HorizonError, RetryLater
from horizon.core.http.errors import (
    MethodNotAllowed,
    NotFound,
    NotImplementedHere,
    RateLimited,
    RequestRejected,
    Unauthenticated,
    ValidationFailed,
)
from horizon.core.http.scim import is_scim, is_unsupported, scim_error
from horizon.core.logging import request_id_var

PROBLEM_JSON = "application/problem+json"
_FIELD = re.compile(r"[a-z_][a-z0-9_]{0,63}")  # how declared fields are named (snake_case)
ERROR_DOCS = "https://docs.horizon.app/errors/"
logger = logging.getLogger("horizon.http")


def problem(
    error: type[HorizonError],
    *,
    detail: str,
    instance: str,
    extra: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    status: int | None = None,
    scim_type: str | None = None,
) -> JSONResponse:
    """The problem response for `error`'s code, title and status (or `status`, for a framework error). In SCIM's shape
    when `instance`, the request's path, is one of its routes."""
    status = status or error.status
    if is_scim(instance):
        return scim_error(status, detail, scim_type=scim_type, headers=headers)
    body: dict[str, Any] = {
        "type": ERROR_DOCS + error.code.replace("_", "-"),
        "title": error.title,
        "status": status,
        "detail": detail,
        "instance": instance,
        "code": error.code,
        "correlation_id": request_id_var.get(),
        **(extra or {}),
    }
    return JSONResponse(body, status_code=status, media_type=PROBLEM_JSON, headers=dict(headers or {}))


def _instance(request: Request) -> str:
    return request.url.path  # the path, never the query: a query string can carry values


async def _horizon_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HorizonError)
    error = type(exc)
    if error.status >= 500 and error.retry_in is not None:
        logger.warning("request refused for now", extra={"code": error.code})
        retry = {"Retry-After": str(error.retry_in)}
        return problem(error, detail=error.title, instance=_instance(request), headers=retry)
    if error.status >= 500:
        logger.error("request failed", extra={"code": error.code}, exc_info=exc)
        return problem(error, detail=error.title, instance=_instance(request))
    headers: dict[str, str] = {}
    if isinstance(exc, Unauthenticated):
        headers = {"WWW-Authenticate": exc.challenge}  # RFC 9110 §11.6.1: a 401 names its scheme
    if isinstance(exc, RateLimited):
        headers = dict(exc.headers)
    if isinstance(exc, RetryLater):
        headers["Retry-After"] = str(exc.retry_after)
    return problem(
        error,
        detail=str(exc) or error.title,
        instance=_instance(request),
        headers=headers,
        scim_type=exc.scim_type,
    )


def _location(parts: tuple[int | str, ...], error_type: str) -> list[str]:
    """The field path, without what the caller chose: a dict key or an unknown field's name is caller text, so
    it becomes `*`; list indexes and declared field names stay."""
    location = [str(part) if isinstance(part, int) or _FIELD.fullmatch(part) else "*" for part in parts]
    if error_type == "extra_forbidden" and location:
        location[-1] = "*"  # the unknown field's name is the caller's
    return location


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = [{"location": _location(tuple(e["loc"]), e["type"]), "type": e["type"]} for e in exc.errors()]
    return problem(
        ValidationFailed,
        detail=f"{len(errors)} field(s) failed validation",
        instance=_instance(request),
        extra={"errors": errors},
    )


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    known: dict[int, type[HorizonError]] = {401: Unauthenticated, 404: NotFound, 405: MethodNotAllowed}
    error = known.get(exc.status_code, RequestRejected)
    if exc.status_code in (404, 405) and is_unsupported(_instance(request)):
        error = NotImplementedHere
    status = None if error is not RequestRejected else exc.status_code  # unmapped: keep the framework's status
    return problem(
        error, detail=error.title, instance=_instance(request), headers=dict(exc.headers or {}), status=status
    )


def install_problem_handlers(app: FastAPI) -> None:
    """Route every error the app raises to a problem response."""
    app.add_exception_handler(HorizonError, _horizon_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
