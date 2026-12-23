"""OpenTelemetry in the backend (issue #74): instrumentation, OTLP export and the tenant attribute."""

import logging
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from horizon.core.logging import configure_logging
from horizon.core.settings import Settings, load_settings
from horizon.core.telemetry import Telemetry, build_telemetry
from horizon.core.tenancy import TENANT_ID_ATTRIBUTE, TenantContext, current_tenant, use_tenant
from horizon.entrypoints.api import create_app

TENANT = TenantContext(uuid.UUID("7d1f0c4e-0000-4000-8000-000000000001"))


@dataclass
class Received:
    """What a loopback HTTP server was sent: (path, content type, body) per request."""

    url: str
    requests: list[tuple[str, str, bytes]] = field(default_factory=list)

    @property
    def paths(self) -> set[str]:
        return {path for path, _, _ in self.requests}


@pytest.fixture
def loopback() -> Iterator[Received]:
    """An HTTP server on 127.0.0.1 that answers 200 to everything and records it (OTLP sink, httpx target)."""
    received = Received(url="")

    class Handler(BaseHTTPRequestHandler):
        def _record(self) -> None:
            body = self.rfile.read(int(self.headers.get("content-length", 0)))
            received.requests.append((self.path, self.headers.get("content-type", ""), body))
            self.send_response(200)
            self.send_header("content-length", "0")
            self.end_headers()

        do_GET = do_POST = _record

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler's name
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    received.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield received
    server.shutdown()
    server.server_close()


def stop(telemetry: Telemetry) -> None:
    telemetry.tracer_provider.shutdown()
    telemetry.meter_provider.shutdown()
    telemetry.logger_provider.shutdown()


# -- Criterion 1: FastAPI, database and HTTP client instrumentation, exported over OTLP ---------------


def test_fastapi_request_makes_a_server_span(spans: InMemorySpanExporter) -> None:
    with TestClient(create_app(load_settings(), readiness_checks={})) as client:
        client.get("/version")

    server = [span for span in spans.get_finished_spans() if span.kind is SpanKind.SERVER]
    assert len(server) == 1, "one span per request: no ASGI send/receive spans"
    assert server[0].name == "GET /version"
    assert server[0].attributes is not None
    assert server[0].attributes["http.route"] == "/version"
    assert server[0].attributes["http.status_code"] == 200


def test_httpx_request_makes_a_client_span(spans: InMemorySpanExporter, loopback: Received) -> None:
    with httpx.Client() as client:
        client.get(f"{loopback.url}/upstream")

    client_spans = [span for span in spans.get_finished_spans() if span.kind is SpanKind.CLIENT]
    assert [span.name for span in client_spans] == ["GET"]
    assert client_spans[0].attributes is not None
    assert client_spans[0].attributes["http.status_code"] == 200


def test_export_targets_the_configured_otlp_endpoint(loopback: Received) -> None:
    telemetry = build_telemetry(Settings(otlp_endpoint=loopback.url), role="api")
    try:
        with telemetry.tracer_provider.get_tracer("test").start_as_current_span("unit of work"):
            pass
        telemetry.meter_provider.get_meter("test").create_counter("horizon.test.counter").add(1)
        assert telemetry.log_handler is not None
        logger = logging.getLogger("horizon.test.export")
        logger.addHandler(telemetry.log_handler)
        logger.warning("exported")
        logger.removeHandler(telemetry.log_handler)
        telemetry.force_flush()
    finally:
        stop(telemetry)

    assert loopback.paths == {"/v1/traces", "/v1/metrics", "/v1/logs"}
    assert {content_type for _, content_type, _ in loopback.requests} == {"application/x-protobuf"}
    traces = ExportTraceServiceRequest.FromString(
        next(body for path, _, body in loopback.requests if path == "/v1/traces")
    )
    resource = {kv.key: kv.value.string_value for kv in traces.resource_spans[0].resource.attributes}
    assert resource["service.name"] == "horizon-api"
    assert resource["deployment.environment.name"] == "local"
    assert traces.resource_spans[0].scope_spans[0].spans[0].name == "unit of work"


def test_no_url_is_exported_or_logged_with_its_query(loopback: Received, caplog: pytest.LogCaptureFixture) -> None:
    """A query can hold a person's address: the identity provider's user search (issue #77)."""
    telemetry = build_telemetry(Settings(otlp_endpoint=loopback.url), role="worker")
    configure_logging(level="INFO", environment="test")
    logging.getLogger().addHandler(caplog.handler)
    try:
        attributes = dict.fromkeys(("http.url", "url.full"), "http://kc.test/users?email=ana@example.test")
        attributes |= {"http.target": "/users?email=ana@example.test", "url.query": "email=ana@example.test"}
        tracer = telemetry.tracer_provider.get_tracer("test")
        with tracer.start_as_current_span("GET", attributes=attributes), httpx.Client() as client:
            client.get(f"{loopback.url}/users", params={"email": "ana@example.test"})
        telemetry.force_flush()
    finally:
        logging.getLogger().removeHandler(caplog.handler)
        stop(telemetry)

    traces = next(body for path, _, body in loopback.requests if path == "/v1/traces")
    assert b"http://kc.test/users" in traces and b"example.test" not in traces.replace(b"kc.test", b"")
    assert "example.test" not in caplog.text


def test_no_endpoint_exports_nothing(loopback: Received, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", loopback.url)  # the standard variable alone turns nothing on
    telemetry = build_telemetry(Settings(otlp_endpoint=None), role="api")
    try:
        with telemetry.tracer_provider.get_tracer("test").start_as_current_span("unit of work"):
            pass
        telemetry.force_flush()
    finally:
        stop(telemetry)

    assert telemetry.log_handler is None
    assert loopback.requests == []


# -- Criterion 3: every span carries tenant.id when a tenant context exists ---------------------------


def test_span_carries_tenant_id_inside_a_tenant_context(spans: InMemorySpanExporter, loopback: Received) -> None:
    app = create_app(load_settings(), readiness_checks={})

    @app.get("/tenant-work")
    async def tenant_work() -> dict[str, str]:
        with use_tenant(TENANT):  # stands in for the auth middleware, which will mint the context
            with trace.get_tracer("test").start_as_current_span("domain work"):
                async with httpx.AsyncClient() as client:
                    await client.get(f"{loopback.url}/upstream")
        return {"status": "done"}

    with TestClient(app) as client:
        client.get("/tenant-work")

    finished = {span.name: span for span in spans.get_finished_spans()}
    assert set(finished) == {"GET /tenant-work", "domain work", "GET"}
    for span in finished.values():
        assert span.attributes is not None
        assert span.attributes[TENANT_ID_ATTRIBUTE] == str(TENANT.tenant_id), span.name


def test_span_has_no_tenant_id_without_context(spans: InMemorySpanExporter) -> None:
    with trace.get_tracer("test").start_as_current_span("before"):
        pass
    with use_tenant(TENANT):
        pass
    with trace.get_tracer("test").start_as_current_span("after"):
        pass

    assert current_tenant() is None
    for span in spans.get_finished_spans():
        assert span.attributes is not None
        assert TENANT_ID_ATTRIBUTE not in span.attributes, span.name


def test_app_factory_keeps_one_telemetry_per_process(spans: InMemorySpanExporter) -> None:
    first, second = create_app(load_settings(), readiness_checks={}), create_app(load_settings(), readiness_checks={})

    for app in (first, second):
        with TestClient(app) as client:
            client.get("/healthz")

    assert len([span for span in spans.get_finished_spans() if span.kind is SpanKind.SERVER]) == 2


def test_an_exported_span_names_the_error_but_not_its_text() -> None:
    """A message or a stack trace can carry business values, and traces must not (12-observability §2)."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from opentelemetry.trace import Status, StatusCode

    from horizon.core.settings import Settings
    from horizon.core.telemetry import build_telemetry

    bodies: list[bytes] = []

    class _Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            bodies.append(self.rfile.read(int(self.headers["content-length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        provider = build_telemetry(Settings(otlp_endpoint=endpoint), role="worker").tracer_provider
        with pytest.raises(ValueError), provider.get_tracer("test").start_as_current_span("parse") as span:
            span.set_status(Status(StatusCode.ERROR, "ValueError: secret-row-42"))
            raise ValueError("secret-row-42")
        provider.force_flush()
        provider.shutdown()
    finally:
        server.shutdown()
        server.server_close()

    sent = b"".join(bodies)
    assert b"parse" in sent and b"ValueError" in sent  # the span and the error's type arrive
    assert b"secret-row-42" not in sent
