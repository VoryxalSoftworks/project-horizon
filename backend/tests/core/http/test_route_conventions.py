"""Every /v1 route follows the conventions: identity and rate limits from api_router, a permission, idempotency
declared on POST, CursorPage on lists. The real app is checked, so a new endpoint without them fails CI."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from fastapi import Depends, FastAPI, WebSocket
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from http_support import as_caller, conventions_app

from horizon.core.auditing import not_audited
from horizon.core.http.conventions import api_router, calls, convention_violations
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.idempotency import idempotency, not_idempotent
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import is_open, no_permission_needed, require_permission
from horizon.core.permissions import Permission
from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app

READ = Depends(require_permission(Permission.DATA_READ))
NO_DATA = Depends(no_planning_data("a test"))  # what the scope declares has its own tests (test_scoped_routes.py)


def test_the_api_follows_the_conventions() -> None:
    assert convention_violations(create_app(load_settings(), readiness_checks={})) == []


def test_only_ones_own_profile_and_accepting_an_invitation_are_open_to_every_signed_in_user() -> None:
    """A route added here answers callers with no role at all: say why in its declaration and in 08 §3."""
    app = create_app(load_settings(), readiness_checks={})
    open_routes = [
        f"{method} {route.path}"
        for route in iter_route_contexts(app.routes)
        if hasattr(route.original_route, "dependant") and any(map(is_open, calls(route.dependant)))
        for method in route.methods or ()
    ]
    assert sorted(open_routes) == [
        "GET /v1/me",
        "GET /v1/me/notification-preferences",
        "GET /v1/notifications",
        "GET /v1/notifications/unread-count",
        "POST /v1/invitations:accept",
        "POST /v1/notifications/{notification_id}:read",
        "POST /v1/notifications:read-all",
        "PUT /v1/me/locale",
        "PUT /v1/me/notification-preferences",
    ]


def test_routes_missing_a_convention_are_listed() -> None:
    app = conventions_app()
    router = api_router(dependencies=[READ, NO_DATA])

    @router.post("/things")
    async def create_thing() -> None: ...

    @router.post("/things:recount", dependencies=[Depends(not_idempotent("it creates nothing"))])
    @not_audited("it changes nothing")
    async def recount() -> None: ...

    @router.post("/orders", dependencies=[Depends(idempotency)])
    async def create_order() -> None: ...

    @router.get("/things")
    async def list_things() -> list[int]:
        return []

    @router.get("/orders")
    async def list_orders(page: PageParams = Depends(page_params)) -> CursorPage[int]:  # noqa: B008
        return CursorPage[int](items=[], next_cursor=None)

    @router.get("/maybe")
    async def maybe_list() -> list[int] | None:
        return None

    @router.get("/seq", response_model=Sequence[int])
    async def seq() -> list[int]:
        return []

    @router.get("/half")
    async def half(limit: int = 10) -> CursorPage[int]:
        return CursorPage[int](items=[], next_cursor=None)

    @router.get("/settings")
    async def settings() -> dict[str, int]:  # an object, not a list
        return {}

    app.include_router(router)

    @app.get("/v1/bare")
    async def bare() -> None: ...

    @app.get("/elsewhere")
    async def elsewhere() -> None: ...

    @app.websocket("/v1/socket")
    async def socket(websocket: WebSocket) -> None: ...

    app.mount("/v1/sub", FastAPI())

    assert convention_violations(app) == [
        "POST /v1/things: declares neither idempotency nor not_idempotent(reason)",
        "POST /v1/things: marked neither audited(actions) nor not_audited(reason)",
        "POST /v1/orders: marked neither audited(actions) nor not_audited(reason)",
        "GET /v1/things: lists without CursorPage",
        "GET /v1/maybe: lists without CursorPage",
        "GET /v1/seq: lists without CursorPage",
        "GET /v1/half: a CursorPage without page_params",
        "GET /v1/bare: not built with api_router (identity and rate limits)",
        "GET /v1/bare: declares neither a permission nor no_permission_needed(reason)",
        "GET /v1/bare: does not say how it keeps to the caller's data scope",
        "GET /elsewhere: outside /v1",
        "APIWebSocketRoute /v1/socket: only API routes, built with api_router",
        "Mount /v1/sub: only API routes, built with api_router",
    ]


def test_a_route_without_a_permission_is_a_violation() -> None:
    app = conventions_app()
    router = api_router(dependencies=[NO_DATA])

    @router.get("/open")
    async def open_to_all() -> None: ...

    @router.get("/guarded", dependencies=[READ])
    async def guarded() -> None: ...

    @router.put("/settings", dependencies=[Depends(require_permission(Permission.SSO_MANAGE))])
    @not_audited("it changes nothing")
    async def put_settings() -> None: ...

    @router.delete("/things/{thing_id}")
    @not_audited("it changes nothing")
    async def delete_thing(thing_id: int) -> None: ...

    app.include_router(router)
    assert convention_violations(app) == [
        "GET /v1/open: declares neither a permission nor no_permission_needed(reason)",
        "DELETE /v1/things/{thing_id}: declares neither a permission nor no_permission_needed(reason)",
    ]


def test_a_route_open_to_every_signed_in_user_declares_it() -> None:
    app = conventions_app()
    router = api_router(dependencies=[NO_DATA])

    @router.get("/me", dependencies=[Depends(no_permission_needed("it describes only the caller"))])
    async def me() -> None: ...

    @router.get("/both", dependencies=[READ, Depends(no_permission_needed("undecided"))])
    async def both() -> None: ...

    app.include_router(router)
    assert convention_violations(app) == ["GET /v1/both: declares both a permission and no_permission_needed(reason)"]


def test_api_routes_need_an_identity() -> None:
    app = conventions_app()
    router = api_router(dependencies=[NO_DATA])

    @router.get("/me")
    async def me() -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(router)
    client = TestClient(app)

    response = client.get("/v1/me")
    assert (response.status_code, response.json()["code"]) == (401, "unauthenticated")
    assert client.get("/v1/me", headers=as_caller(uuid.uuid4())).json() == {"ok": "yes"}
