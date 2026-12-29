"""The API contract, `api/openapi.yaml`, says what the API answers and requires (09-api-design §3.3, §3.4).

FastAPI's schema knows the success responses. `install_contract` adds the rest from what the routes declare:
- each `/v1` operation's errors, as `application/problem+json` (`Problem`), one response per status. Their `code`
  is an enum of the codes that can answer it, so a generated client branches on typed codes. The errors come
  from the operation's dependencies (identity, rate limits, roles, idempotency, pages, workflows) and from the
  route's own `raises(...)`, whose `adds` names the members that an error adds to its problem. They replace FastAPI's
  default `422`, whose shape the API never answers;
  The routes of SCIM answer in SCIM's shape (`ScimError`), which has no `code`;
- the bearer token every `/v1` operation needs, and the permission, as `x-permission` (absent from an operation open
  to every signed-in caller). The developer portal lists what an API key can call from it;
- the optional `Idempotency-Key` header of a `POST` that takes `Depends(idempotency)`.

`contract_violations(app)` lists the operations that miss any of this. A test runs it on the real app, so a new
route that does not declare its errors fails CI.

The internal admin console has a contract of its own, `api/console.openapi.yaml`, made the same way for its `prefix`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from pydantic import TypeAdapter

from horizon.core.errors import HorizonError
from horizon.core.http.conventions import PREFIX, calls
from horizon.core.http.errors import (
    Additions,
    RequestTooLarge,
    ValidationFailed,
    declared_additions,
    declared_errors,
    raises,
)
from horizon.core.http.idempotency import HEADER as IDEMPOTENCY_KEY
from horizon.core.http.idempotency import idempotency
from horizon.core.http.permissions import declared_permission
from horizon.core.http.problems import PROBLEM_JSON
from horizon.core.http.scim import SCIM_JSON, is_scim

BEARER = "bearerAuth"
PERMISSION = "x-permission"  # the permission an operation needs; absent from one open to every signed-in caller
_PROBLEM_REF = "#/components/schemas/Problem"
_FASTAPI_SCHEMAS = ("HTTPValidationError", "ValidationError")

_PROBLEM: dict[str, Any] = {
    "type": "object",
    "description": "RFC 9457 problem details (09-api-design §3.3). Nothing the caller sent is echoed.",
    "required": ["type", "title", "status", "detail", "instance", "code"],
    "properties": {
        "type": {"type": "string", "format": "uri", "description": "The error's documentation"},
        "title": {"type": "string"},
        "status": {"type": "integer"},
        "detail": {"type": "string"},
        "instance": {"type": "string", "description": "The request's path, without its query"},
        "code": {"type": "string", "description": "Stable: never renamed or reused"},
        "correlation_id": {"type": ["string", "null"], "description": "The request id (X-Request-ID)"},
        "errors": {
            "type": "array",
            "description": "Only for validation_failed: where and why, never the value",
            "items": {"$ref": "#/components/schemas/ProblemFieldError"},
        },
    },
}
_FIELD_ERROR: dict[str, Any] = {
    "type": "object",
    "required": ["location", "type"],
    "properties": {
        "location": {"type": "array", "items": {"type": ["string", "integer"]}},
        "type": {"type": "string"},
    },
}
_SCIM_REF = "#/components/schemas/ScimError"
_SCIM_ERROR: dict[str, Any] = {
    "type": "object",
    "description": "An error of SCIM (RFC 7644 §3.12). Nothing the caller sent is echoed.",
    "required": ["schemas", "status", "detail"],
    "properties": {
        "schemas": {"type": "array", "items": {"type": "string"}},
        "status": {"type": "string"},
        "scimType": {"type": "string"},
        "detail": {"type": "string"},
    },
}
_CREDENTIAL = "A user's access token (a JWT), or an API key of the tenant (`hzk_...`, 08 §2)"
_IDEMPOTENCY_HEADER: dict[str, Any] = {
    "name": IDEMPOTENCY_KEY,
    "in": "header",
    "required": False,
    "description": "Retry with the same key to get the first answer again (09-api-design §3.4)",
    "schema": {"type": "string", "minLength": 1, "maxLength": 255, "pattern": "^[\\x21-\\x7e]+$"},
}


def install_contract(app: FastAPI, *, prefix: str = PREFIX, credential: str = _CREDENTIAL) -> None:
    """Make `app.openapi()` the contract of the operations under `prefix`: FastAPI's schema with the declarations above.
    `credential` says in words what the bearer token is."""

    schema = app.openapi  # FastAPI's: every argument of the app, rebuilt when routes are added
    declared: list[int] = []  # the id of the schema the declarations were added to

    def openapi() -> dict[str, Any]:
        spec = schema()
        if declared != [id(spec)]:
            _declare(app, spec, prefix, credential)
            declared[:] = [id(spec)]
        return spec

    app.openapi = openapi  # type: ignore[method-assign]


def _routes(app: FastAPI, prefix: str) -> Iterator[tuple[str, str, APIRoute, set[Callable[..., Any]]]]:
    """`(method, path, route, dependency calls)` of every operation under `prefix`."""
    for context in iter_route_contexts(app.routes):
        route, path = context.original_route, context.path_format or ""
        if not isinstance(route, APIRoute) or not path.startswith(prefix + "/"):
            continue
        found = set(calls(context.dependant))
        for method in sorted(context.methods or ()):
            yield method.lower(), path, route, found


def _declare(app: FastAPI, spec: dict[str, Any], prefix: str, credential: str) -> None:
    for method, path, route, found in _routes(app, prefix):
        operation = spec["paths"][path][method]
        operation["security"] = [{BEARER: []}]
        for call in found:
            if (permission := declared_permission(call)) is not None:
                operation[PERMISSION] = str(permission)
        errors: set[type[HorizonError]] = set(declared_errors(route.endpoint) or ())
        for call in found:
            errors.update(declared_errors(call) or ())
        errors.add(RequestTooLarge)  # the body limit reads the declared Content-Length of any request
        scim = is_scim(path)
        if _validated(operation) and not scim:  # SCIM's routes read the request themselves, and answer 400
            errors.add(ValidationFailed)
        if idempotency in found:
            operation.setdefault("parameters", []).append(dict(_IDEMPOTENCY_HEADER))
        responses = {s: r for s, r in operation["responses"].items() if s != "422"}  # FastAPI's shape
        responses.update(_scim_errors(errors) if scim else _problems(errors))
        if not scim:
            _add_members(spec, responses, declared_additions(route.endpoint))
        operation["responses"] = dict(sorted(responses.items()))
    components = spec.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    for name in _FASTAPI_SCHEMAS:
        schemas.pop(name, None)
    schemas.update({"Problem": _PROBLEM, "ProblemFieldError": _FIELD_ERROR})
    if any(is_scim(path) for path in spec["paths"]):
        schemas["ScimError"] = _SCIM_ERROR
    components["schemas"] = dict(sorted(schemas.items()))
    components["securitySchemes"] = {BEARER: {"type": "http", "scheme": "bearer", "description": credential}}


def _validated(operation: dict[str, Any]) -> bool:
    """Whether FastAPI validates something of the request: a body, or a parameter it declares."""
    declared = [p for p in operation.get("parameters", []) if p["name"] != IDEMPOTENCY_KEY]
    return bool(declared) or "requestBody" in operation


def _problems(errors: set[type[HorizonError]]) -> dict[str, Any]:
    by_status: dict[int, list[type[HorizonError]]] = defaultdict(list)
    for error in errors:
        by_status[error.status].append(error)
    responses: dict[str, Any] = {}
    for status, group in by_status.items():
        group.sort(key=lambda error: error.code)
        code = {"type": "object", "properties": {"code": {"type": "string", "enum": [e.code for e in group]}}}
        responses[str(status)] = {
            "description": "; ".join(dict.fromkeys(e.title for e in group)),
            "content": {PROBLEM_JSON: {"schema": {"allOf": [{"$ref": _PROBLEM_REF}, code]}}},
        }
    return responses


def _add_members(spec: dict[str, Any], responses: dict[str, Any], additions: Additions) -> None:
    """What errors add to their problems. Optional: another code of the same status does not have it."""
    schemas = spec.setdefault("components", {}).setdefault("schemas", {})
    for error, members in additions.items():
        code = responses[str(error.status)]["content"][PROBLEM_JSON]["schema"]["allOf"][1]
        for name, kind in members.items():
            schema = TypeAdapter(kind).json_schema(mode="serialization", ref_template="#/components/schemas/{model}")
            for model, found in schema.pop("$defs", {}).items():
                schemas.setdefault(model, found)
            code["properties"][name] = {**schema, "description": f"Only for {error.code}"}


def _scim_errors(errors: set[type[HorizonError]]) -> dict[str, Any]:
    titles: dict[int, set[str]] = defaultdict(set)
    for error in errors:
        titles[error.status].add(error.title)
    content = {SCIM_JSON: {"schema": {"$ref": _SCIM_REF}}}
    return {str(s): {"description": "; ".join(sorted(found)), "content": content} for s, found in titles.items()}


def contract_violations(app: FastAPI, *, prefix: str = PREFIX) -> list[str]:
    """`METHOD path: what is missing`, for every operation under `prefix` the contract does not fully declare."""
    spec = app.openapi()
    problems: list[str] = []
    for method, path, route, found in _routes(app, prefix):
        where = f"{method.upper()} {path}"
        operation = spec["paths"][path][method]
        if declared_errors(route.endpoint) is None:
            problems.append(f"{where}: declares no errors (raises(...))")
        if operation.get("security") != [{BEARER: []}]:
            problems.append(f"{where}: no bearer token (security)")
        names = {parameter["name"] for parameter in operation.get("parameters", [])}
        if idempotency in found and IDEMPOTENCY_KEY not in names:
            problems.append(f"{where}: no Idempotency-Key header")
        for status, response in operation["responses"].items():
            if status[0] not in "45":
                continue
            content = response.get("content", {})
            if is_scim(path):
                if content != {SCIM_JSON: {"schema": {"$ref": _SCIM_REF}}}:
                    problems.append(f"{where}: {status} is not a ScimError")
            elif list(content) != [PROBLEM_JSON]:
                problems.append(f"{where}: {status} is not {PROBLEM_JSON}")
            elif content[PROBLEM_JSON].get("schema", {}).get("allOf", [{}])[0] != {"$ref": _PROBLEM_REF}:
                problems.append(f"{where}: {status} is not a Problem")
        if "401" not in operation["responses"]:
            problems.append(f"{where}: no 401")
        if _validated(operation) and not is_scim(path) and "422" not in operation["responses"]:
            problems.append(f"{where}: no 422")
    if any(name in spec.get("components", {}).get("schemas", {}) for name in _FASTAPI_SCHEMAS):
        problems.append("FastAPI's HTTPValidationError is in the contract")
    return problems


__all__ = ["BEARER", "contract_violations", "install_contract", "raises"]
