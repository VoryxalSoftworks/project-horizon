"""Errors as Problem Details (09-api-design §3.3): every error response is application/problem+json with a
stable code and the request id, and echoes nothing the caller sent."""

from __future__ import annotations

import logging
import uuid

import pytest
from fastapi.testclient import TestClient
from http_support import conventions_app
from pydantic import BaseModel

from horizon.core.errors import HorizonError
from horizon.core.http.errors import ServingBusy, Unauthenticated
from horizon.modules.tenancy.domain.errors import TenantSlugTaken


class Body(BaseModel):
    name: str
    size: int


class Strict(BaseModel, extra="forbid"):
    counts: dict[str, int]
    rows: list[int]


def client() -> TestClient:
    app = conventions_app()

    @app.get("/conflict")
    async def conflict() -> None:
        raise TenantSlugTaken("another tenant already has this slug")

    @app.get("/fault")
    async def fault() -> None:
        raise HorizonError("connection pool exhausted on db-7")

    @app.get("/busy")
    async def busy() -> None:
        raise ServingBusy("the serving store did not answer; try again")

    @app.get("/bug")
    async def bug() -> None:
        raise RuntimeError("boom")

    @app.post("/things")
    async def things(body: Body) -> Body:
        return body

    @app.post("/strict")
    async def strict(body: Strict) -> Strict:
        return body

    @app.get("/private")
    async def private() -> None:
        raise Unauthenticated("a valid access token is required")

    return TestClient(app, raise_server_exceptions=False)


def test_a_horizon_error_is_a_problem_document() -> None:
    response = client().get("/conflict?secret=1", headers={"x-request-id": "req-1"})

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "https://docs.horizon.app/errors/tenant-slug-taken",
        "title": "Slug already taken",
        "status": 409,
        "detail": "another tenant already has this slug",
        "instance": "/conflict",  # never the query string
        "code": "tenant_slug_taken",
        "correlation_id": "req-1",
    }


def test_a_fault_answers_with_its_title_only() -> None:
    body = client().get("/fault").json()

    assert (body["status"], body["code"], body["detail"]) == (500, "internal_error", "Internal error")
    assert "db-7" not in str(body)


def test_an_unhandled_exception_is_a_problem_document_too() -> None:
    response = client().get("/bug")

    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "internal_error"


def test_a_validation_failure_names_fields_never_values() -> None:
    secret = f"cnpj-{uuid.uuid4()}"
    response = client().post("/things", json={"name": 7, "size": secret})

    body = response.json()
    assert response.status_code == 422 and body["code"] == "validation_failed"
    assert body["errors"] == [
        {"location": ["body", "name"], "type": "string_type"},
        {"location": ["body", "size"], "type": "int_parsing"},
    ]
    assert secret not in response.text


def test_unknown_routes_and_methods_have_codes() -> None:
    assert client().get("/nowhere").json()["code"] == "not_found"
    response = client().delete("/conflict")
    assert (response.status_code, response.json()["code"]) == (405, "method_not_allowed")
    assert response.headers["allow"] == "GET"


def test_caller_chosen_keys_are_not_echoed() -> None:
    caller_text = "Cliente ACME CNPJ 12.345"
    response = client().post("/strict", json={"counts": {caller_text: "x"}, "rows": [1, "y"], caller_text: 1})

    body = response.json()
    assert response.status_code == 422 and caller_text not in response.text
    assert sorted(body["errors"], key=str) == sorted(
        [
            {"location": ["body", "counts", "*"], "type": "int_parsing"},
            {"location": ["body", "rows", "1"], "type": "int_parsing"},
            {"location": ["body", "*"], "type": "extra_forbidden"},
        ],
        key=str,
    )


def test_a_401_names_its_scheme() -> None:
    response = client().get("/private")

    assert (response.status_code, response.headers["www-authenticate"]) == (401, "Bearer")


def test_a_transient_refusal_says_when_to_retry_and_logs_no_traceback(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="horizon"):
        response = client().get("/busy")

    assert (response.status_code, response.headers["retry-after"]) == (503, "1")
    assert response.json()["code"] == "serving_busy"
    logged = [record for record in caplog.records if getattr(record, "code", None) == "serving_busy"]
    assert [(record.levelno, record.exc_info) for record in logged] == [(logging.WARNING, None)]
