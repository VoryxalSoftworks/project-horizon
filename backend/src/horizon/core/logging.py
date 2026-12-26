"""Structured JSON logs that carry the request and trace ids.

`configure_logging()` sends every logger, uvicorn's included, through one handler that writes one JSON
object per line to stdout. `RequestContextMiddleware` binds a request id and a trace id to the context of
each HTTP request, so every line logged while serving it carries both, and writes one `request` line when
the request ends.

Ids: a valid inbound `X-Request-ID` is kept (it is echoed in the response); otherwise one is generated. The
trace id is the active OpenTelemetry span's (horizon.core.telemetry), so a log line and its trace join up;
without a span it comes from a valid W3C `traceparent` header, otherwise it is generated. Inside a tenant
context every line also carries `tenant_id`.

Never log business values (quantities, prices, names) or personal data: pass ids and counts in `extra`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, TextIO

from opentelemetry import trace
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from horizon.core.tenancy import current_tenant

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)
# The tenant whose work is running: set by `bind_tenant` (workflow activities). Absent from lines outside it.
tenant_id_var: ContextVar[str | None] = ContextVar("tenant_id", default=None)

REQUEST_ID_HEADER = "x-request-id"
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_TRACEPARENT = re.compile(r"[0-9a-f]{2}-(?P<trace_id>[0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}")
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

# Attributes every LogRecord has; anything else on a record came from `extra=` and is logged as a field.
_RECORD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName", "color_message"}

http_logger = logging.getLogger("horizon.http")
# Logged instead of the raw path when no route matched: raw paths can carry ids or arbitrary client text.
UNMATCHED_PATH = "<unmatched>"


class JsonFormatter(logging.Formatter):
    """One JSON object per record: timestamp, level, logger, message, ids, environment, extras."""

    def __init__(self, environment: str) -> None:
        super().__init__()
        self._environment = environment

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")[:-6] + "Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None),
            "trace_id": getattr(record, "trace_id", None),
            "environment": self._environment,
        }
        payload.update({k: v for k, v in vars(record).items() if k not in _RECORD_ATTRIBUTES and k not in payload})
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class _StdoutHandler(logging.StreamHandler[TextIO]):
    """Writes to whatever `sys.stdout` is at emit time, so redirected or captured output still gets logs."""

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stdout
        super().emit(record)


def current_trace_id() -> str | None:
    """The trace id that log lines carry now: the running span's, or the request's without telemetry."""
    span_context = trace.get_current_span().get_span_context()
    return format(span_context.trace_id, "032x") if span_context.is_valid else trace_id_var.get()


class _ContextFilter(logging.Filter):
    """Copies the request, trace and tenant ids onto the record. Only ids that exist: OTLP rejects null values."""

    def filter(self, record: logging.LogRecord) -> bool:
        tenant = current_tenant()
        ids = {
            "request_id": request_id_var.get(),
            "trace_id": current_trace_id(),
            "tenant_id": str(tenant.tenant_id) if tenant is not None else tenant_id_var.get(),
        }
        for name, value in ids.items():
            if value is not None:
                setattr(record, name, value)
        return True


@contextmanager
def bind_tenant(tenant_id: str) -> Iterator[None]:
    """Every line logged inside the block carries `tenant_id`.

    Logs only: the id is an unverified claim (workflow inputs), not a `TenantContext`, so spans don't get it.
    """
    token = tenant_id_var.set(tenant_id)
    try:
        yield
    finally:
        tenant_id_var.reset(token)


def configure_logging(*, level: str, environment: str, extra_handlers: Sequence[logging.Handler] = ()) -> None:
    """Route all logging through one JSON handler on stdout, plus `extra_handlers` (the OTLP log handler).

    Safe to call more than once: each call replaces the root handlers.
    """
    handler = _StdoutHandler()
    handler.setFormatter(JsonFormatter(environment))
    root = logging.getLogger()
    for old in root.handlers[:]:
        root.removeHandler(old)
    for each in (handler, *extra_handlers):
        if not any(isinstance(existing, _ContextFilter) for existing in each.filters):
            each.addFilter(_ContextFilter())
        root.addHandler(each)
    root.setLevel(level)
    for name in _UVICORN_LOGGERS:
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    # RequestContextMiddleware writes the access line, with ids; uvicorn's own would duplicate it.
    logging.getLogger("uvicorn.access").disabled = True
    # httpx logs each request with its whole URL, whose query can hold a person's address (the identity provider's
    # user search). Its spans say the rest.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # At debug level, httpcore logs the answer's headers: a webhook's receiver writes those.
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _request_id(headers: Headers) -> str:
    inbound = headers.get(REQUEST_ID_HEADER, "")
    return inbound if _REQUEST_ID.fullmatch(inbound) else secrets.token_hex(16)


def _trace_id(headers: Headers) -> str:
    match = _TRACEPARENT.fullmatch(headers.get("traceparent", ""))
    if match and match["trace_id"] != "0" * 32:
        return match["trace_id"]
    return secrets.token_hex(16)


class RequestContextMiddleware:
    """Binds request and trace ids, logs each request, and turns an unhandled error into a generic 500."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        request_id = _request_id(headers)
        request_token = request_id_var.set(request_id)
        trace_token = trace_id_var.set(_trace_id(headers))
        started = time.perf_counter()
        status = 500
        response_started = False

        async def send_with_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                status, response_started = message["status"], True
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except asyncio.CancelledError:
            if not response_started:
                status = 499  # the client went away before the response
            raise
        except Exception:
            http_logger.exception("unhandled error")
            if not response_started:
                await _send_internal_error(send_with_id, request_id, scope.get("path", ""))
        finally:
            route = scope.get("route")
            http_logger.info(
                "request",
                extra={
                    "method": scope["method"],
                    "path": getattr(route, "path", UNMATCHED_PATH),
                    "status": status,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
            request_id_var.reset(request_token)
            trace_id_var.reset(trace_token)


async def _send_internal_error(send: Send, request_id: str, path: str) -> None:
    # The problem document of horizon.core.http.problems, written here: this middleware sits outside the app.
    body = json.dumps(
        {
            "type": "https://docs.horizon.app/errors/internal-error",
            "title": "Internal error",
            "status": 500,
            "detail": "Internal error",
            "instance": path,
            "code": "internal_error",
            "correlation_id": request_id,
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 500,
            "headers": [(b"content-type", b"application/problem+json"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})
