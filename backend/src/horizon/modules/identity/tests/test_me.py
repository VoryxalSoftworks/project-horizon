"""`GET /v1/me` (issue #253): the caller, and the permissions of their roles. The tenant's record is a stand-in
here; `tests/migrations/test_me.py` reads it from PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import ASGIApp, Receive, Scope, Send

from horizon.core.data_scope import DataScope, Dimension, Limit
from horizon.core.http.identity import RequestIdentity
from horizon.core.http.problems import install_problem_handlers
from horizon.core.permissions import MATRIX, ROLES, permissions_for
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.identity.api import router
from horizon.modules.identity.application import preferences
from horizon.modules.tenancy import api as tenancy

TENANT = TenantContext(uuid.UUID("7c0d1f5e-0000-4000-8000-000000000253"))
SCOPE = DataScope(uuid.uuid4(), (Limit(Dimension.LOCATION, 3, ("South", "North")),))


class SignedIn:
    """Every request comes from this caller, as if their token had been verified."""

    def __init__(self, app: ASGIApp, identity: RequestIdentity) -> None:
        self.app = app
        self.identity = identity

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope.setdefault("state", {})["identity"] = self.identity
        await self.app(scope, receive, send)


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    async def get_tenant(_work: object, context: TenantContext, _cache: object = None) -> tenancy.Tenant:
        if context != TENANT:
            raise tenancy.TenantNotFound("the tenant of this context does not exist")
        return tenancy.Tenant(context.tenant_id, "acme", "Acme", "active", datetime(2026, 1, 1, tzinfo=UTC))

    async def get_locale(_work: object, _context: TenantContext, _user_id: str) -> str:
        return "es-419"

    async def data_scope_of(_work: object, _context: TenantContext, user_id: str) -> DataScope | None:
        return SCOPE if user_id == "limited" else None

    monkeypatch.setattr(tenancy, "data_scope_of", data_scope_of)
    monkeypatch.setattr(tenancy, "get_tenant", get_tenant)
    monkeypatch.setattr(preferences, "get_locale", get_locale)
    app = FastAPI()
    install_problem_handlers(app)
    app.state.rate_limiter = None
    app.include_router(router)
    app.state.unit_of_work = object.__new__(UnitOfWork)  # never used: get_tenant and get_locale are the stand-ins
    return app


def me(app: FastAPI, *roles: str, name: str | None = None, tenant: TenantContext = TENANT) -> Any:  # noqa: ANN401
    app.add_middleware(SignedIn, identity=RequestIdentity(tenant, "4f1c-user", frozenset(roles), name))
    return TestClient(app).get("/v1/me")


@pytest.mark.parametrize("roles", [*[(role,) for role in sorted(ROLES)], ("viewer", "approver"), ("viewer", "other")])
def test_me_answers_the_caller_and_what_their_roles_grant(app: FastAPI, roles: tuple[str, ...]) -> None:
    response = me(app, *roles, name="Ana Souza")

    assert response.status_code == 200
    assert response.json() == {
        "user_id": "4f1c-user",
        "display_name": "Ana Souza",
        "tenant": {"id": str(TENANT.tenant_id), "name": "Acme"},
        "roles": sorted(roles),
        "permissions": sorted(set().union(*(MATRIX.get(role, frozenset()) for role in roles))),
        "locale": "es-419",
        "data_scope": {"limits": []},
    }
    assert set(response.json()["permissions"]) == permissions_for(roles)


def test_a_token_with_no_role_is_answered(app: FastAPI) -> None:
    response = me(app)

    assert response.status_code == 200
    assert (response.json()["roles"], response.json()["permissions"]) == ([], [])


def test_a_limited_caller_sees_their_own_scope(app: FastAPI) -> None:
    app.add_middleware(SignedIn, identity=RequestIdentity(TENANT, "limited", frozenset({"viewer"})))
    limits = [{"hierarchy": "location", "level": 3, "codes": ["South", "North"]}]
    assert TestClient(app).get("/v1/me").json()["data_scope"] == {"limits": limits}


def test_the_name_stays_out_of_logs() -> None:
    assert "Ana" not in repr(RequestIdentity(TENANT, "4f1c-user", frozenset(), "Ana Souza"))


def test_a_token_without_a_name_has_none(app: FastAPI) -> None:
    assert me(app, "viewer").json()["display_name"] is None


def test_me_without_a_token_is_401(app: FastAPI) -> None:
    response = TestClient(app).get("/v1/me")

    assert (response.status_code, response.json()["code"]) == (401, "unauthenticated")
    assert response.headers["content-type"] == "application/problem+json"


def test_a_tenant_without_a_record_is_not_found(app: FastAPI) -> None:
    response = me(app, "viewer", tenant=TenantContext(uuid.uuid4()))

    assert (response.status_code, response.json()["code"]) == (404, "tenant_not_found")


@pytest.mark.parametrize("body", [{"locale": "fr"}, {"locale": "pt"}, {"locale": None}, {}])
def test_an_unsupported_locale_is_refused(app: FastAPI, body: dict[str, object]) -> None:
    app.add_middleware(SignedIn, identity=RequestIdentity(TENANT, "4f1c-user"))
    response = TestClient(app).put("/v1/me/locale", json=body)

    assert response.status_code == 422


def test_an_api_key_has_no_locale(app: FastAPI) -> None:
    app.add_middleware(SignedIn, identity=RequestIdentity(TENANT, "a-key", key_permissions=frozenset()))
    client = TestClient(app)
    refused = client.put("/v1/me/locale", json={"locale": "en"})

    assert client.get("/v1/me").json()["locale"] is None
    assert (refused.status_code, refused.json()["code"]) == (403, "forbidden")
