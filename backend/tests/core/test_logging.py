import json
import logging
import re
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from starlette.datastructures import Headers

from horizon.core.logging import UNMATCHED_PATH, _request_id, _trace_id
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext, use_tenant
from horizon.entrypoints.api import create_app

HEX32 = re.compile(r"^[0-9a-f]{32}$")
TENANT_ID = uuid.UUID("7d1f0c4e-0000-4000-8000-000000000002")
TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


@pytest.fixture
def app() -> FastAPI:
    app = create_app(load_settings(), readiness_checks={})

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail that must not leak")

    @app.get("/series/{series_id}")
    async def series(series_id: str) -> dict[str, str]:
        return {"series_id": series_id}

    @app.get("/work")
    async def work() -> dict[str, str]:
        logging.getLogger("horizon.modules.example").info("work done", extra={"series_count": 3})
        return {"status": "done"}

    @app.get("/tenant-work")
    async def tenant_work() -> dict[str, str]:
        with use_tenant(TenantContext(TENANT_ID)):
            logging.getLogger("horizon.modules.example").info("tenant work done")
        return {"status": "done"}

    return app


def log_lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """Every line the process wrote must be one JSON object."""
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def request_line(lines: list[dict[str, Any]]) -> dict[str, Any]:
    return next(line for line in lines if line["message"] == "request")


def test_request_log_is_json_with_request_and_trace_ids(app: FastAPI, capsys: pytest.CaptureFixture[str]) -> None:
    with TestClient(app) as client:
        response = client.get("/healthz")

    line = request_line(log_lines(capsys))
    assert HEX32.match(response.headers["x-request-id"])
    assert line["request_id"] == response.headers["x-request-id"]
    assert HEX32.match(line["trace_id"])
    assert line["level"] == "info"
    assert line["logger"] == "horizon.http"
    assert (line["method"], line["path"], line["status"]) == ("GET", "/healthz", 200)
    assert line["duration_ms"] >= 0
    assert line["timestamp"].endswith("Z")


def test_inbound_traceparent_and_request_id_are_used(app: FastAPI, capsys: pytest.CaptureFixture[str]) -> None:
    with TestClient(app) as client:
        response = client.get("/healthz", headers={"traceparent": TRACEPARENT, "x-request-id": "req-123.a_b"})

    line = request_line(log_lines(capsys))
    assert response.headers["x-request-id"] == "req-123.a_b"
    assert line["request_id"] == "req-123.a_b"
    assert line["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"


@pytest.mark.parametrize(
    ("request_id", "traceparent"),
    [
        ("has spaces; and <tags>", "00-00000000000000000000000000000000-00f067aa0ba902b7-01"),
        ("x" * 129, "not-a-traceparent"),
    ],
)
def test_invalid_request_id_and_traceparent_are_replaced(
    app: FastAPI, capsys: pytest.CaptureFixture[str], request_id: str, traceparent: str
) -> None:
    with TestClient(app) as client:
        response = client.get("/healthz", headers={"x-request-id": request_id, "traceparent": traceparent})

    line = request_line(log_lines(capsys))
    assert HEX32.match(response.headers["x-request-id"])
    assert HEX32.match(line["trace_id"])
    assert line["trace_id"] != "0" * 32


def test_application_log_lines_carry_the_request_ids(app: FastAPI, capsys: pytest.CaptureFixture[str]) -> None:
    with TestClient(app) as client:
        response = client.get("/work", headers={"traceparent": TRACEPARENT})

    lines = log_lines(capsys)
    line = next(line for line in lines if line["message"] == "work done")
    assert line["request_id"] == response.headers["x-request-id"]
    assert line["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert line["series_count"] == 3


def test_unhandled_error_is_logged_with_ids_and_returns_generic_500(
    app: FastAPI, capsys: pytest.CaptureFixture[str]
) -> None:
    with TestClient(app) as client:
        response = client.get("/boom")

    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "https://docs.horizon.app/errors/internal-error",
        "title": "Internal error",
        "status": 500,
        "detail": "Internal error",
        "instance": "/boom",
        "code": "internal_error",
        "correlation_id": response.headers["x-request-id"],
    }
    assert "internal detail" not in response.text
    lines = log_lines(capsys)
    error = next(line for line in lines if line["level"] == "error")
    assert error["request_id"] == response.headers["x-request-id"]
    assert "RuntimeError" in error["exception"]
    assert request_line(lines)["status"] == 500


def test_log_lines_outside_a_request_have_no_ids(capsys: pytest.CaptureFixture[str]) -> None:
    create_app(load_settings(), readiness_checks={})
    logging.getLogger("horizon.test").warning("startup note")

    line = next(line for line in log_lines(capsys) if line["message"] == "startup note")
    assert line["request_id"] is None
    assert line["trace_id"] is None
    assert line["environment"] == "local"


def test_request_line_logs_the_route_template_not_the_ids_in_the_path(
    app: FastAPI, capsys: pytest.CaptureFixture[str]
) -> None:
    with TestClient(app) as client:
        client.get("/series/s_0042?store=12")

    line = request_line(log_lines(capsys))
    assert line["path"] == "/series/{series_id}"
    assert "s_0042" not in str(line)
    assert "store" not in str(line)


def test_uvicorn_formatting_hints_are_dropped(capsys: pytest.CaptureFixture[str]) -> None:
    create_app(load_settings(), readiness_checks={})
    logging.getLogger("uvicorn.error").info("Started server process [%d]", 1, extra={"color_message": "x"})

    line = next(line for line in log_lines(capsys) if line["logger"] == "uvicorn.error")
    assert line["message"] == "Started server process [1]"
    assert "color_message" not in line


def test_unmatched_paths_are_not_logged(app: FastAPI, capsys: pytest.CaptureFixture[str]) -> None:
    with TestClient(app) as client:
        assert client.get("/customers/c_123/secret-name").status_code == 404

    line = request_line(log_lines(capsys))
    assert line["path"] == UNMATCHED_PATH
    assert "c_123" not in str(line)


def test_ids_with_a_trailing_newline_are_replaced() -> None:
    headers = Headers({"x-request-id": "req-1\n", "traceparent": TRACEPARENT + "\n"})

    assert _request_id(headers) != "req-1\n"
    assert _trace_id(headers) != "4bf92f3577b34da6a3ce929d0e0e4736"


def test_log_line_carries_span_trace_id_and_tenant_id(
    app: FastAPI, capsys: pytest.CaptureFixture[str], spans: InMemorySpanExporter
) -> None:
    with TestClient(app) as client:
        client.get("/tenant-work")

    lines = log_lines(capsys)
    server = next(span for span in spans.get_finished_spans() if span.kind is SpanKind.SERVER)
    trace_id = format(server.context.trace_id, "032x")
    work = next(line for line in lines if line["message"] == "tenant work done")
    assert work["trace_id"] == trace_id
    assert work["tenant_id"] == str(TENANT_ID)
    assert request_line(lines)["trace_id"] == trace_id
    assert "tenant_id" not in request_line(lines)  # written after the tenant context ended
