"""The API contract declares what the API answers and requires (09-api-design §3.3, §3.4; issue #232): every
`/v1` operation's errors as problem details with their codes, the bearer token, and `Idempotency-Key` where a
`POST` takes it. The real app is checked, so a route that misses a declaration fails CI."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import Depends
from http_support import conventions_app
from pydantic import BaseModel

from horizon.core.auditing import not_audited
from horizon.core.http.contract import BEARER, contract_violations, install_contract, raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import Forbidden
from horizon.core.http.idempotency import idempotency, not_idempotent
from horizon.core.http.permissions import require_permission
from horizon.core.http.problems import PROBLEM_JSON
from horizon.core.http.scim import SCIM_JSON, is_scim
from horizon.core.permissions import Permission
from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app
from horizon.modules.ingestion.domain.errors import UploadNotFound, UploadNotReady

PROBLEM = "#/components/schemas/Problem"


def _spec() -> dict[str, Any]:
    return create_app(load_settings(), readiness_checks={}).openapi()


def _operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (method, path, operation)
        for path, item in spec["paths"].items()
        if path.startswith("/v1/")
        for method, operation in item.items()
    ]


def _codes(operation: dict[str, Any], status: str) -> list[str]:
    schema = operation["responses"][status]["content"][PROBLEM_JSON]["schema"]
    assert schema["allOf"][0] == {"$ref": PROBLEM}
    codes: list[str] = schema["allOf"][1]["properties"]["code"]["enum"]
    return codes


def test_the_api_declares_its_contract() -> None:
    app = create_app(load_settings(), readiness_checks={})
    assert contract_violations(app) == []


@pytest.mark.whole
def test_every_error_is_a_problem_with_its_codes() -> None:
    spec = _spec()
    for method, path, operation in _operations(spec):
        errors = {status: r for status, r in operation["responses"].items() if status[0] in "45"}
        assert {"401", "413", "429", "503"} <= errors.keys(), f"{method} {path}"
        # every route needs a permission, but those open to every signed-in user; the locale refuses API keys
        open_to_all = path in {"/v1/me", "/v1/invitations:accept"}
        assert ("403" in errors) != open_to_all, f"{method} {path}"
        for status, response in errors.items():
            if is_scim(path):  # SCIM has a shape of its own, without a code
                assert response["content"] == {SCIM_JSON: {"schema": {"$ref": "#/components/schemas/ScimError"}}}
                continue
            assert list(response["content"]) == [PROBLEM_JSON], f"{method} {path} {status}"
            assert all(code.islower() for code in _codes(operation, status))
    assert "HTTPValidationError" not in str(spec) and "ValidationError" not in spec["components"]["schemas"]


@pytest.mark.whole
def test_every_operation_names_the_permission_it_needs() -> None:
    spec = _spec()
    open_to_all = {path for _, path, operation in _operations(spec) if "x-permission" not in operation}
    assert open_to_all == {
        "/v1/me",
        "/v1/me/locale",
        "/v1/me/notification-preferences",
        "/v1/invitations:accept",
        "/v1/notifications",
        "/v1/notifications/unread-count",
        "/v1/notifications/{notification_id}:read",
        "/v1/notifications:read-all",
    }
    assert {operation.get("x-permission") for _, _, operation in _operations(spec)} <= {None, *map(str, Permission)}
    assert spec["paths"]["/v1/forecast-runs"]["get"]["x-permission"] == "data.read"
    assert spec["paths"]["/v1/forecast-runs"]["post"]["x-permission"] == "forecast_runs.start"
    assert spec["paths"]["/v1/api-keys"]["get"]["x-permission"] == "api_keys.manage"


def test_an_operation_names_the_errors_its_use_case_raises() -> None:
    operation = _spec()["paths"]["/v1/uploads/{upload_id}/mappings/{dataset}"]["get"]
    assert _codes(operation, "404") == ["mapping_not_found", "upload_not_found"]
    assert _codes(operation, "409") == ["upload_not_ready"]
    assert _codes(operation, "422") == ["validation_failed"]
    assert _codes(operation, "401") == ["unauthenticated"]
    assert _codes(operation, "503") == ["identity_unavailable"]


def test_a_route_that_starts_work_may_find_it_unavailable() -> None:
    paths = _spec()["paths"]
    assert "workflows_unavailable" in _codes(paths["/v1/uploads/{upload_id}:complete"]["post"], "503")
    assert "workflows_unavailable" not in _codes(paths["/v1/uploads/{upload_id}"]["get"], "503")


@pytest.mark.whole
def test_every_v1_operation_needs_the_bearer_token_and_the_probes_none() -> None:
    spec = _spec()
    schemes = spec["components"]["securitySchemes"]
    assert list(schemes) == [BEARER] and (schemes[BEARER]["type"], schemes[BEARER]["scheme"]) == ("http", "bearer")
    assert "access token" in schemes[BEARER]["description"] and "API key" in schemes[BEARER]["description"]
    for method, path, operation in _operations(spec):
        assert operation["security"] == [{BEARER: []}], f"{method} {path}"
    for path in ("/healthz", "/readyz", "/version"):
        for operation in spec["paths"].get(path, {}).values():
            assert "security" not in operation and not any(s[0] in "45" for s in operation["responses"])


def test_an_idempotent_post_declares_the_optional_key_and_others_do_not() -> None:
    paths = _spec()["paths"]
    created = [p for p in paths["/v1/uploads"]["post"]["parameters"] if p["name"] == "Idempotency-Key"]
    assert created == [
        {
            "name": "Idempotency-Key",
            "in": "header",
            "required": False,
            "description": "Retry with the same key to get the first answer again (09-api-design §3.4)",
            "schema": {"type": "string", "minLength": 1, "maxLength": 255, "pattern": "^[\\x21-\\x7e]+$"},
        }
    ]
    assert {"invalid_idempotency_key"} <= set(_codes(paths["/v1/uploads"]["post"], "400"))
    complete = paths["/v1/uploads/{upload_id}:complete"]["post"]
    assert all(p["name"] != "Idempotency-Key" for p in complete.get("parameters", []))


def test_routes_missing_a_declaration_are_listed() -> None:
    app = conventions_app()
    router = api_router()

    @router.post("/orders", dependencies=[Depends(idempotency), Depends(require_permission(Permission.DATA_READ))])
    @not_audited("a test")
    async def create_order() -> None: ...

    @router.get("/orders/{order_id}", dependencies=[Depends(require_permission(Permission.DATA_READ))])
    @raises(UploadNotFound, UploadNotReady, Forbidden)
    async def read_order(order_id: int) -> None: ...

    @router.post("/orders:recount", dependencies=[Depends(not_idempotent("it creates nothing"))])
    @not_audited("a test")
    @raises()
    async def recount() -> None: ...

    app.include_router(router)
    install_contract(app)

    assert contract_violations(app) == ["POST /v1/orders: declares no errors (raises(...))"]
    spec = app.openapi()
    read = spec["paths"]["/v1/orders/{order_id}"]["get"]
    assert _codes(read, "404") == ["upload_not_found"] and _codes(read, "403") == ["forbidden"]
    assert "403" not in spec["paths"]["/v1/orders:recount"]["post"]["responses"]  # no role check, no 403


def test_the_guard_names_a_contract_that_lost_a_declaration() -> None:
    app = conventions_app()
    router = api_router()

    @router.post("/orders", dependencies=[Depends(idempotency)])
    @not_audited("a test")
    @raises()
    async def create_order(order_id: int) -> None: ...

    app.include_router(router)
    install_contract(app)
    operation = app.openapi()["paths"]["/v1/orders"]["post"]
    del operation["security"]
    operation["parameters"] = [p for p in operation["parameters"] if p["name"] != "Idempotency-Key"]
    operation["responses"]["422"] = {"description": "x", "content": {"application/json": {}}}
    operation["responses"]["409"] = {"description": "x", "content": {PROBLEM_JSON: {"schema": {"type": "object"}}}}
    app.openapi()["components"]["schemas"]["HTTPValidationError"] = {}

    assert contract_violations(app) == [
        "POST /v1/orders: no bearer token (security)",
        "POST /v1/orders: no Idempotency-Key header",
        "POST /v1/orders: 409 is not a Problem",
        "POST /v1/orders: 422 is not application/problem+json",
        "FastAPI's HTTPValidationError is in the contract",
    ]


def test_raises_takes_only_api_errors() -> None:
    with pytest.raises(TypeError, match="HorizonError"):
        raises(ValueError)  # type: ignore[arg-type]


class _Order(BaseModel):
    id: int


def test_an_error_declares_what_it_adds_to_its_problem() -> None:
    app = conventions_app()
    router = api_router()

    @router.get("/orders/{order_id}", dependencies=[Depends(require_permission(Permission.DATA_READ))])
    @raises(UploadNotFound, UploadNotReady, adds={UploadNotReady: {"orders": list[_Order]}})
    async def read_order(order_id: int) -> None: ...

    app.include_router(router)
    install_contract(app)

    spec = app.openapi()
    read = spec["paths"]["/v1/orders/{order_id}"]["get"]
    added = read["responses"]["409"]["content"][PROBLEM_JSON]["schema"]["allOf"][1]
    assert added["properties"] == {
        "code": {"type": "string", "enum": ["upload_not_ready"]},
        "orders": {
            "type": "array",
            "items": {"$ref": "#/components/schemas/_Order"},
            "description": "Only for upload_not_ready",
        },
    }
    assert "required" not in added  # another code of the same status does not have it
    assert spec["components"]["schemas"]["_Order"]["properties"].keys() == {"id"}
    assert _codes(read, "404") == ["upload_not_found"]
    assert "orders" not in str(read["responses"]["404"])
    assert contract_violations(app) == []


def test_only_a_declared_error_adds_to_its_problem() -> None:
    with pytest.raises(TypeError, match="does not declare"):
        raises(UploadNotFound, adds={UploadNotReady: {"orders": list[int]}})


def test_a_router_added_later_is_declared_too() -> None:
    app = conventions_app()
    install_contract(app)
    assert app.openapi()["paths"] == {}
    router = api_router()

    @router.get("/late")
    @raises()
    async def late() -> None: ...

    app.include_router(router)
    assert app.openapi()["paths"]["/v1/late"]["get"]["security"] == [{BEARER: []}]
    assert contract_violations(app) == []


def test_a_database_route_may_answer_a_missing_tenant_context() -> None:
    operation = _spec()["paths"]["/v1/uploads/{upload_id}"]["get"]
    assert _codes(operation, "500") == ["tenant_context_missing"]
