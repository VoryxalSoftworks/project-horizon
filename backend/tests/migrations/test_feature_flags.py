"""Feature flags per tenant (issue #80): evaluated the same way by the API and the workers, changed by a tenant
admin, audited, and isolated per tenant, on a migrated throwaway database and the local stack.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from test_ingestion import ACTOR, new_tenant, runtime
from test_upload_routes import VIEWER, Api, HeaderIdentity

from horizon.core.cache import TenantCache
from horizon.core.db_roles import API, WORKER
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.domain import flags

pytestmark = pytest.mark.integration

ADMIN = ("tenant-admin",)
LATER = date(2099, 1, 1)
OPT_IN = tenancy.Flag("planning.scenarios", "planning", LATER, "scenario planning", frozenset({"ci"}), True)
DARK = tenancy.Flag("forecasting.review", "forecasting", LATER, "the review screen", frozenset({"local"}))


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two test flags in place of the product's: one a tenant may choose, one set per environment."""
    monkeypatch.setattr(flags, "REGISTRY", (OPT_IN, DARK))


def with_app[T](scenario: Callable[[Api], Awaitable[T]]) -> T:
    """The real app, started with its lifespan, its tenant cache included."""

    async def run() -> T:
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            return await scenario(Api(http, app))

    return asyncio.run(run())


async def choose(api: Api, tenant: TenantContext, key: str, enabled: bool, roles: tuple[str, ...] = ADMIN) -> Any:  # noqa: ANN401, FBT001
    return await api.http.put(f"/v1/feature-flags/{key}", json={"enabled": enabled}, headers=api.caller(tenant, roles))


async def states(api: Api, tenant: TenantContext) -> dict[str, bool]:
    response = await api.http.get("/v1/feature-flags", headers=api.caller(tenant, VIEWER))
    assert response.status_code == 200
    return {flag["key"]: flag["enabled"] for flag in response.json()["flags"]}


def test_the_route_answers_the_callers_tenant_flags(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> tuple[dict[str, bool], dict[str, bool], dict[str, bool]]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        before = await states(api, acme)
        assert (await choose(api, acme, "planning.scenarios", True)).status_code == 200
        return before, await states(api, acme), await states(api, globex)

    before, acme, globex = with_app(scenario)

    # The local environment's defaults, in key order; then acme's own choice, which never reaches globex.
    assert list(before) == ["forecasting.review", "planning.scenarios"]
    assert before == {"forecasting.review": True, "planning.scenarios": False}
    assert acme == {"forecasting.review": True, "planning.scenarios": True}
    assert globex == before


def test_only_a_tenant_admin_changes_a_flag_and_only_one_that_is_a_tenant_choice(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> list[tuple[int, str | None]]:
        acme = await new_tenant(tenants, "acme")
        answers = [
            await choose(api, acme, "planning.scenarios", True, VIEWER),
            await choose(api, acme, "planning.scenarios", True, ("planning-admin",)),
            await choose(api, acme, "forecasting.review", False),
            await choose(api, acme, "forecasting.reveiw", False),
        ]
        return [(answer.status_code, answer.json().get("code")) for answer in answers]

    assert with_app(scenario) == [
        (403, "forbidden"),
        (403, "forbidden"),
        (409, "flag_not_tenant_choice"),
        (404, "flag_not_found"),
    ]


def test_a_change_records_an_audit_event(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> list[tuple[Any, ...]]:
        acme = await new_tenant(tenants, "acme")
        for enabled in (True, True, False):  # the second changes nothing and records nothing
            assert (await choose(api, acme, "planning.scenarios", enabled)).status_code == 200
        async with runtime(API) as (work, _), work.transaction(acme) as conn:
            result = await conn.exec_driver_sql(
                "SELECT actor_type, target_type, target_id, details FROM audit.events "
                "WHERE action = 'feature_flag.changed' ORDER BY occurred_at"
            )
            return [tuple(row) for row in result]

    events = with_app(scenario)

    assert events == [
        ("user", "feature_flag", "planning.scenarios", {"state": "on", "previous": "default"}),
        ("user", "feature_flag", "planning.scenarios", {"state": "off", "previous": "on"}),
    ]


def test_two_first_changes_at_once_are_recorded_one_after_the_other(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> list[tuple[Any, ...]]:
        async with runtime(API) as (work, _):
            acme = await new_tenant(tenants, "acme")
            await asyncio.gather(
                tenancy.set_flag(work, acme, "planning.scenarios", True, actor=ACTOR),
                tenancy.set_flag(work, acme, "planning.scenarios", False, actor=ACTOR),
            )
            async with work.transaction(acme) as conn:
                result = await conn.exec_driver_sql(
                    "SELECT details FROM audit.events WHERE action = 'feature_flag.changed' ORDER BY occurred_at"
                )
                return [row[0] for row in result]

    events = asyncio.run(scenario())  # in either order: `occurred_at` is when each transaction began

    first, second = sorted(events, key=lambda details: details["previous"] != "default")
    assert first["previous"] == "default"
    assert second["previous"] == first["state"] != second["state"]


def test_a_change_is_seen_at_once_despite_the_cache(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> list[bool]:
        url = load_settings().cache_url
        assert url is not None
        valkey = Redis.from_url(url.get_secret_value())
        cache = TenantCache(valkey)
        try:
            async with runtime(API) as (work, _):
                acme = await new_tenant(tenants, "acme")
                seen = [await tenancy.flag_enabled(work, acme, "planning.scenarios", "ci", cache)]  # now cached
                await tenancy.set_flag(work, acme, "planning.scenarios", False, actor=ACTOR, cache=cache)
                seen.append(await tenancy.flag_enabled(work, acme, "planning.scenarios", "ci", cache))
        finally:
            await valkey.aclose()
        return seen

    assert asyncio.run(scenario()) == [True, False]


def test_an_activity_reads_the_flag_of_its_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    """A worker evaluates with its own database role, and sees only its tenant's choice."""

    async def scenario() -> tuple[bool, bool, dict[str, bool]]:
        async with runtime(API) as (work, _):
            acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
            await tenancy.set_flag(work, acme, "planning.scenarios", True, actor=ACTOR)
        async with runtime(WORKER) as (work, _):
            return (
                await tenancy.flag_enabled(work, acme, "planning.scenarios", "production"),
                await tenancy.flag_enabled(work, globex, "planning.scenarios", "production"),
                await tenancy.feature_flags(work, globex, "production"),
            )

    acme, globex, everything = asyncio.run(scenario())

    assert (acme, globex) == (True, False)
    assert everything == {"planning.scenarios": False, "forecasting.review": False}


def test_one_tenants_choices_are_invisible_to_another(migrated: str, tenants: list[TenantContext]) -> None:
    """Forced RLS on tenancy.feature_flags: another tenant's rows are neither read nor written."""

    async def scenario() -> tuple[int, str]:
        async with runtime(API) as (work, _):
            acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
            await tenancy.set_flag(work, acme, "planning.scenarios", True, actor=ACTOR)
            async with work.transaction(globex) as conn:
                visible = (await conn.exec_driver_sql("SELECT count(*) FROM tenancy.feature_flags")).scalar_one()
            try:
                async with work.transaction(globex) as conn:
                    await conn.execute(
                        text("INSERT INTO tenancy.feature_flags (tenant_id, key, enabled) VALUES (:id, 'x.y', false)"),
                        {"id": acme.tenant_id},
                    )
            except Exception as error:  # noqa: BLE001 - the policy's refusal, whatever the driver wraps it in
                return visible, str(error)
            return visible, "inserted"

    visible, refused = asyncio.run(scenario())

    assert visible == 0
    assert "row-level security" in refused
