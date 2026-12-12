"""Role checks of /v1 routes (08 §3): the roles the API knows are the realm's, and a route allows only the
roles it names."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from http_support import conventions_app
from starlette.types import ASGIApp, Receive, Scope, Send

from horizon.core.http.conventions import api_router
from horizon.core.http.identity import RequestIdentity
from horizon.core.http.roles import ROLES, TENANT_ADMIN, VIEWER, require_any_role, require_roles
from horizon.core.tenancy import TenantContext

REALM = Path(__file__).parents[4] / "infra" / "keycloak" / "horizon-realm.json"


def test_the_roles_are_the_realms() -> None:
    realm = json.loads(REALM.read_text(encoding="utf-8"))
    assert {role["name"] for role in realm["roles"]["client"]["horizon-api"]} == ROLES


def test_a_check_names_only_roles_of_the_realm() -> None:
    with pytest.raises(ValueError, match="roles of the realm"):
        require_roles("superuser", action="do anything")
    with pytest.raises(ValueError, match="roles of the realm"):
        require_roles(action="do anything")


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

    @router.get("/admin-only", dependencies=[Depends(require_roles(TENANT_ADMIN, action="manage things"))])
    async def admin_only() -> dict[str, str]:
        return {"ok": "yes"}

    @router.get("/members", dependencies=[Depends(require_any_role(action="read things"))])
    async def members() -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(router)
    return TestClient(app)


@pytest.mark.parametrize(
    ("path", "roles", "status"),
    [
        ("/v1/admin-only", "tenant-admin", 200),
        ("/v1/admin-only", f"{VIEWER},{TENANT_ADMIN}", 200),
        ("/v1/admin-only", VIEWER, 403),
        ("/v1/admin-only", "", 403),
        ("/v1/members", VIEWER, 200),
        ("/v1/members", "", 403),
        ("/v1/members", "not-a-role", 403),
    ],
)
def test_a_route_allows_only_the_roles_it_names(path: str, roles: str, status: int) -> None:
    response = client().get(path, headers={"x-roles": roles})
    assert response.status_code == status
    if status == 403:
        problem = response.json()
        assert problem["code"] == "forbidden" and response.headers["content-type"] == "application/problem+json"
        assert TENANT_ADMIN not in problem.get("detail", "")  # says what is refused, never who may
