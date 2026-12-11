"""Every /v1 route follows the conventions: identity and rate limits from api_router, idempotency declared on
POST, CursorPage on lists. The real app is checked, so a new endpoint without them fails CI."""

from __future__ import annotations

import uuid

from fastapi import Depends
from fastapi.testclient import TestClient
from http_support import as_caller, conventions_app

from horizon.core.http.conventions import api_router, convention_violations
from horizon.core.http.idempotency import idempotency, not_idempotent
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app


def test_the_api_follows_the_conventions() -> None:
    assert convention_violations(create_app(load_settings(), readiness_checks={})) == []


def test_routes_missing_a_convention_are_listed() -> None:
    app = conventions_app()
    router = api_router()

    @router.post("/things")
    async def create_thing() -> None: ...

    @router.post("/things:recount", dependencies=[Depends(not_idempotent("it creates nothing"))])
    async def recount() -> None: ...

    @router.post("/orders", dependencies=[Depends(idempotency)])
    async def create_order() -> None: ...

    @router.get("/things")
    async def list_things() -> list[int]:
        return []

    @router.get("/orders")
    async def list_orders(page: PageParams = Depends(page_params)) -> CursorPage[int]:  # noqa: B008
        return CursorPage[int](items=[], next_cursor=None)

    app.include_router(router)

    @app.get("/v1/bare")
    async def bare() -> None: ...

    assert convention_violations(app) == [
        "POST /v1/things: declares neither idempotency nor not_idempotent(reason)",
        "GET /v1/things: lists without CursorPage",
        "GET /v1/bare: not built with api_router (identity and rate limits)",
    ]


def test_api_routes_need_an_identity() -> None:
    app = conventions_app()
    router = api_router()

    @router.get("/me")
    async def me() -> dict[str, str]:
        return {"ok": "yes"}

    app.include_router(router)
    client = TestClient(app)

    response = client.get("/v1/me")
    assert (response.status_code, response.json()["code"]) == (401, "unauthenticated")
    assert client.get("/v1/me", headers=as_caller(uuid.uuid4())).json() == {"ok": "yes"}
