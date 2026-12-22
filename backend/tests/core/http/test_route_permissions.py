"""Permission checks of /v1 routes (08 §3): a route lets through only callers whose roles grant its permission."""

from __future__ import annotations

import uuid

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from http_support import conventions_app
from starlette.types import ASGIApp, Receive, Scope, Send

from horizon.core.http.conventions import api_router
from horizon.core.http.identity import RequestIdentity
from horizon.core.http.permissions import declared_permission, is_open, no_permission_needed, require_permission
from horizon.core.permissions import APPROVER, TENANT_ADMIN, VIEWER, Permission
from horizon.core.tenancy import TenantContext


def test_a_check_names_a_permission() -> None:
    with pytest.raises(ValueError, match="needs a Permission"):
        require_permission("users.manage")  # type: ignore[arg-type]


def test_a_check_declares_its_permission() -> None:
    assert declared_permission(require_permission(Permission.AUDIT_READ)) is Permission.AUDIT_READ
    assert declared_permission(lambda: None) is None


def test_a_route_open_to_every_signed_in_user_says_why() -> None:
    declaration = no_permission_needed("it describes only the caller")
    assert is_open(declaration) and declared_permission(declaration) is None
    assert not is_open(require_permission(Permission.AUDIT_READ))
    with pytest.raises(ValueError, match="needs a reason"):
        no_permission_needed(" ")


class Roles:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            roles = dict(scope["headers"]).get(b"x-roles", b"").decode()
            identity = RequestIdentity(TenantContext(uuid.uuid4()), "u", frozenset(filter(None, roles.split(","))))
            scope.setdefault("state", {})["identity"] = identity
        await self.app(scope, receive, send)


def client() -> TestClient:
    app = conventions_app()
    app.add_middleware(Roles)
    router = api_router()

    @router.get("/members", dependencies=[Depends(require_permission(Permission.USERS_MANAGE))])
    async def members() -> dict[str, str]:
        return {"ok": "yes"}

    @router.get("/data", dependencies=[Depends(require_permission(Permission.DATA_READ))])
    async def data() -> dict[str, str]:
        return {"ok": "yes"}

    @router.get("/open", dependencies=[Depends(no_permission_needed("a test"))])
    async def open_to_all() -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(router)
    return TestClient(app)


@pytest.mark.parametrize(
    ("path", "roles", "status"),
    [
        ("/v1/members", TENANT_ADMIN, 200),
        ("/v1/members", f"{VIEWER},{TENANT_ADMIN}", 200),
        ("/v1/members", f"{VIEWER},{APPROVER}", 403),
        ("/v1/data", VIEWER, 200),
        ("/v1/data", APPROVER, 200),
        ("/v1/data", "not-a-role", 403),
    ],
)
def test_a_caller_without_the_permission_is_forbidden(path: str, roles: str, status: int) -> None:
    response = client().get(path, headers={"x-roles": roles})
    assert response.status_code == status
    if status == 403:
        problem = response.json()
        assert problem["code"] == "forbidden" and response.headers["content-type"] == "application/problem+json"
        assert TENANT_ADMIN not in problem.get("detail", "")  # says what is refused, never who may


@pytest.mark.parametrize("path", ["/v1/members", "/v1/data"])
def test_a_token_with_no_role_may_call_nothing_that_needs_a_permission(path: str) -> None:
    response = client().get(path, headers={"x-roles": ""})
    assert (response.status_code, response.json()["code"]) == (403, "forbidden")


@pytest.mark.parametrize("roles", ["", "not-a-role", VIEWER])
def test_an_open_route_answers_every_signed_in_user(roles: str) -> None:
    assert client().get("/v1/open", headers={"x-roles": roles}).status_code == 200
