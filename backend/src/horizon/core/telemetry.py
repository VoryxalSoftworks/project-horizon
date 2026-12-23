"""OpenTelemetry for every Horizon process: traces, metrics and logs over OTLP/HTTP.

The OTLP contract is the same in every environment (12-observability-and-reliability §2): a process
exports to `HORIZON_OTLP_ENDPOINT`. Locally that is the `lgtm` container of the local stack; deployed, it
is the OpenTelemetry collector. With no endpoint the process still traces (log lines carry trace ids) but
exports nothing. Standard `OTEL_EXPORTER_OTLP_*` variables, such as headers, still apply.

`configure_telemetry()` installs the providers once per process and instruments the database driver
(asyncpg) and the HTTP client (httpx); `instrument_app()` adds the server spans and HTTP metrics of one
FastAPI app. Every span started while a tenant context is bound carries `tenant.id`.

Database spans carry the statement text, never its parameters, so no business value reaches a trace. For
the same reason an exported span names an error's type and drops its message and stack trace; the logs
keep them.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass

from fastapi import FastAPI
from opentelemetry import context, metrics, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.logs import set_logger_provider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status
from opentelemetry.util.types import Attributes

from horizon import __version__
from horizon.core.settings import Settings
from horizon.core.tenancy import TENANT_ID_ATTRIBUTE, current_tenant

DEPLOYMENT_ENVIRONMENT = "deployment.environment.name"
_ERROR_TEXT = frozenset({"exception.message", "exception.stacktrace"})
# Attributes that hold a request's URL, whose query can carry a value: an address looked up at the identity provider.
_URLS = frozenset({"http.url", "url.full", "http.target"})
_QUERY = "url.query"


class TenantSpanProcessor(SpanProcessor):
    """Tags every span with `tenant.id` when it starts inside a tenant context."""

    def on_start(self, span: Span, parent_context: context.Context | None = None) -> None:
        tenant = current_tenant()
        if tenant is not None:
            span.set_attribute(TENANT_ID_ATTRIBUTE, str(tenant.tenant_id))


def _without_queries(attributes: Attributes) -> Attributes:
    return {
        name: value.split("?", 1)[0] if name in _URLS and isinstance(value, str) else value
        for name, value in (attributes or {}).items()
        if name != _QUERY
    }


def _redacted(span: ReadableSpan) -> ReadableSpan:
    """`span` with its errors reduced to their type (no status description, exception message or stack) and its URLs
    without their query."""
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=_without_queries(span.attributes),
        events=[
            Event(e.name, {k: v for k, v in (e.attributes or {}).items() if k not in _ERROR_TEXT}, e.timestamp)
            for e in span.events
        ],
        links=span.links,
        kind=span.kind,
        status=Status(span.status.status_code),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class _RedactingExporter(SpanExporter):
    def __init__(self, exporter: SpanExporter) -> None:
        self._exporter = exporter

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._exporter.export([_redacted(span) for span in spans])

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)


class _NotFromOpenTelemetry(logging.Filter):
    """Keeps the exporters' own warnings out of the OTLP log pipeline, so a failed export can't feed itself."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith("opentelemetry")


@dataclass(frozen=True, slots=True)
class Telemetry:
    """The providers of one process. `log_handler` is None when nothing is exported."""

    tracer_provider: TracerProvider
    meter_provider: MeterProvider
    logger_provider: LoggerProvider
    log_handler: logging.Handler | None

    def force_flush(self) -> None:
        """Send whatever is buffered now (the API calls it on shutdown). Providers also flush at process exit."""
        self.tracer_provider.force_flush()
        self.meter_provider.force_flush()
        self.logger_provider.force_flush()


def build_telemetry(settings: Settings, role: str) -> Telemetry:
    """Providers for the runtime role `role` (`api`, `worker`, ...), exporting to the configured endpoint."""
    resource = Resource.create(
        {SERVICE_NAME: f"horizon-{role}", SERVICE_VERSION: __version__, DEPLOYMENT_ENVIRONMENT: settings.environment}
    )
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(TenantSpanProcessor())
    logger_provider = LoggerProvider(resource=resource)
    readers: list[MetricReader] = []
    log_handler: logging.Handler | None = None

    if settings.otlp_endpoint is not None:
        base = settings.otlp_endpoint.rstrip("/")
        traces = _RedactingExporter(OTLPSpanExporter(endpoint=f"{base}/v1/traces"))
        tracer_provider.add_span_processor(BatchSpanProcessor(traces))
        readers.append(PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=f"{base}/v1/metrics")))
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{base}/v1/logs")))
        log_handler = LoggingHandler(logger_provider=logger_provider)
        log_handler.addFilter(_NotFromOpenTelemetry())

    return Telemetry(
        tracer_provider, MeterProvider(resource=resource, metric_readers=readers), logger_provider, log_handler
    )


_configured: Telemetry | None = None
_configure_lock = threading.Lock()


def configure_telemetry(settings: Settings, role: str) -> Telemetry:
    """Install the providers globally and instrument asyncpg and httpx. Once per process; later calls return it."""
    global _configured
    with _configure_lock:
        if _configured is None:
            telemetry = build_telemetry(settings, role)
            trace.set_tracer_provider(telemetry.tracer_provider)
            metrics.set_meter_provider(telemetry.meter_provider)
            set_logger_provider(telemetry.logger_provider)
            # Neither instrumentor types its constructor.
            asyncpg = AsyncPGInstrumentor()  # type: ignore[no-untyped-call]
            asyncpg.instrument(tracer_provider=telemetry.tracer_provider)
            httpx = HTTPXClientInstrumentor()  # type: ignore[no-untyped-call]
            httpx.instrument(tracer_provider=telemetry.tracer_provider, meter_provider=telemetry.meter_provider)
            _configured = telemetry
        return _configured


def instrument_app(app: FastAPI, telemetry: Telemetry) -> None:
    """Server spans and HTTP server metrics for every request `app` serves."""
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=telemetry.tracer_provider,
        meter_provider=telemetry.meter_provider,
        exclude_spans=["receive", "send"],  # one span per request, not one per ASGI message
    )
