"""A tenant's segmentation settings over HTTP (issue #111), on a migrated throwaway database and the local stack. Run
`make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_ingestion import new_tenant, runtime
from test_upload_routes import VIEWER, Api, HeaderIdentity

from horizon.core.db_roles import API, WORKER
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app
from horizon.modules.inventory.domain.segmentation import DEFAULT_SERVICE_LEVELS

pytestmark = pytest.mark.integration

ROUTE = "/v1/inventory/segmentation-settings"
PLANNER = ("supply-planner",)
DEFAULTS = {
    **{"a_share": 0.8, "b_share": 0.95, "x_limit": 0.5, "y_limit": 1.0},
    "service_levels": dict(DEFAULT_SERVICE_LEVELS),
}
OWN = {**DEFAULTS, "a_share": 0.7, "service_levels": {**DEFAULT_SERVICE_LEVELS, "AX": 0.995}}


def with_tenants(
    tenants: list[TenantContext], scenario: Callable[[Api, TenantContext, TenantContext], Awaitable[None]]
) -> None:
    async def main() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            await scenario(Api(http, app), acme, globex)

    asyncio.run(main())


async def read(api: Api, tenant: TenantContext) -> Any:  # noqa: ANN401
    response = await api.http.get(ROUTE, headers=api.caller(tenant, VIEWER))
    assert response.status_code == 200, response.text
    return response.json()


def test_a_tenant_has_the_defaults_until_it_saves_its_own(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, globex: TenantContext) -> None:
        assert await read(api, acme) == DEFAULTS
        for body in (OWN, OWN, {**OWN, "b_share": 0.9}):  # the second changes nothing
            saved = await api.http.put(ROUTE, json=body, headers=api.caller(acme, PLANNER))
            assert saved.status_code == 200 and saved.json() == body, saved.text
        assert await read(api, acme) == {**OWN, "b_share": 0.9}
        assert await read(api, globex) == DEFAULTS
        async with runtime(API) as (work, _), work.transaction(acme) as connection:
            found = await connection.execute(
                text("SELECT count(*) FROM audit.events WHERE action = 'segmentation_settings.changed'")
            )
            versions = await connection.execute(text("SELECT count(*) FROM inventory.segmentation_settings"))
            assert (found.scalar_one(), versions.scalar_one()) == (2, 2)

    with_tenants(tenants, scenario)


def test_settings_that_make_no_sense_are_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme, PLANNER)
        for change, code in (
            ({"a_share": 0.96}, "invalid_segmentation_settings"),
            ({"x_limit": 1.0}, "invalid_segmentation_settings"),
            ({"b_share": 1.5}, "validation_failed"),
            ({"service_levels": {"AX": 0.9}}, "validation_failed"),
            ({"service_levels": {**DEFAULT_SERVICE_LEVELS, "AX": 98}}, "validation_failed"),  # not a percentage
        ):
            refused = await api.http.put(ROUTE, json={**DEFAULTS, **change}, headers=me)
            assert (refused.status_code, refused.json()["code"]) == (422, code), change
        assert await read(api, acme) == DEFAULTS

    with_tenants(tenants, scenario)


def test_saving_needs_the_inventory_policies_permission(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        refused = await api.http.put(ROUTE, json=OWN, headers=api.caller(acme, VIEWER))
        assert refused.status_code == 403 and await read(api, acme) == DEFAULTS

    with_tenants(tenants, scenario)


def test_no_other_tenant_reads_or_writes_the_settings_and_a_version_never_changes(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api, acme: TenantContext, globex: TenantContext) -> None:
        saved = await api.http.put(ROUTE, json=OWN, headers=api.caller(acme, PLANNER))
        assert saved.status_code == 200, saved.text
        for role in (API, WORKER):
            async with runtime(role) as (work, _):
                async with work.transaction(globex) as connection:
                    seen = await connection.execute(text("SELECT count(*) FROM inventory.segmentation_settings"))
                    assert seen.scalar_one() == 0
                with pytest.raises(DBAPIError):
                    async with work.transaction(globex) as connection:
                        await connection.execute(
                            text(
                                "INSERT INTO inventory.segmentation_settings VALUES"
                                " (:tenant, gen_random_uuid(), 0.1, 0.2, 0.1, 0.2, '{}', now())"
                            ),
                            {"tenant": acme.tenant_id},
                        )
                with pytest.raises(DBAPIError):
                    async with work.transaction(acme) as connection:
                        await connection.execute(text("UPDATE inventory.segmentation_settings SET a_share = 0.1"))

    with_tenants(tenants, scenario)
