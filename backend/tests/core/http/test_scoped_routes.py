"""How a route keeps to the caller's data scope (issue #562)."""

from __future__ import annotations

import uuid
from typing import cast

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from http_support import as_caller, conventions_app

from horizon.core.data_scope import DataScope, Dimension, Limit, current_scope
from horizon.core.http.conventions import api_router, convention_violations
from horizon.core.http.data_scope import inside, no_planning_data, whole_tenant
from horizon.core.http.identity import RequestIdentity
from horizon.core.http.permissions import no_permission_needed
from horizon.core.unit_of_work import UnitOfWork

TENANT = uuid.uuid4()
SCOPE = DataScope(uuid.uuid4(), (Limit(Dimension.LOCATION, 3, ("South",)),))
OPEN = Depends(no_permission_needed("a test"))


def app() -> FastAPI:
    made = conventions_app()
    router = api_router(dependencies=[OPEN])

    @router.get("/inside", dependencies=[Depends(inside)])
    async def part() -> dict[str, bool]:
        return {"limited": current_scope() == SCOPE, "free": current_scope() is None}

    @router.get("/whole", dependencies=[Depends(whole_tenant)])
    async def whole() -> dict[str, bool]:
        return {"answered": True}

    @router.get("/none", dependencies=[Depends(no_planning_data("a test"))])
    async def none() -> dict[str, bool]:
        return {"answered": True}

    made.include_router(router)
    return made


def client(made: FastAPI) -> TestClient:
    async def find(_: UnitOfWork, identity: RequestIdentity) -> DataScope | None:
        return SCOPE if identity.user_id == "limited" else None

    made.state.find_data_scope = find
    made.state.unit_of_work = UnitOfWork(cast(object, None))  # type: ignore[arg-type]
    return TestClient(made, raise_server_exceptions=False)


def test_a_limited_caller_gets_their_part_and_is_refused_the_whole() -> None:
    http, limited, free = client(app()), as_caller(TENANT, "limited"), as_caller(TENANT, "free")
    assert http.get("/v1/inside", headers=limited).json() == {"limited": True, "free": False}
    assert http.get("/v1/inside", headers=free).json() == {"limited": False, "free": True}
    refused = http.get("/v1/whole", headers=limited)
    assert (refused.status_code, refused.json()["code"]) == (403, "outside_data_scope")
    assert http.get("/v1/whole", headers=free).status_code == 200
    assert http.get("/v1/none", headers=limited).status_code == 200


@pytest.mark.parametrize("missing", ["find_data_scope", "unit_of_work"])
def test_without_a_way_to_know_the_scope_nothing_is_answered(missing: str) -> None:
    made = app()
    http = client(made)
    delattr(made.state, missing)
    for path in ("/v1/inside", "/v1/whole"):
        assert http.get(path, headers=as_caller(TENANT, "free")).status_code == 500


def test_a_route_that_does_not_say_how_it_keeps_the_data_scope_is_listed() -> None:
    made = app()
    router = api_router(dependencies=[OPEN])

    @router.get("/new")
    async def new() -> dict[str, int]:
        return {}

    @router.get("/both", dependencies=[Depends(whole_tenant), Depends(inside)])
    async def both() -> dict[str, int]:
        return {}

    made.include_router(router)
    assert convention_violations(made) == [
        "GET /v1/new: does not say how it keeps to the caller's data scope",
        "GET /v1/both: declares several ways to keep to the data scope (inside, whole tenant)",
    ]


def test_a_reason_is_needed() -> None:
    with pytest.raises(ValueError, match="reason"):
        no_planning_data(" ")
