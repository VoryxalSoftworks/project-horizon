"""A member's data scope over HTTP (issue #562): who sets it, what is kept of each change, and that it stays in its
tenant, on a migrated throwaway database and the local stack. What a limited member then reads and changes is in
`test_data_scope_routes.py`.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from test_ingestion import new_tenant, runtime
from test_upload_routes import VIEWER, Api, HeaderIdentity

from horizon.core.db_roles import API, IDENTITY
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app

pytestmark = pytest.mark.integration

ADMIN = ("tenant-admin",)
SOUTH = {"limits": [{"hierarchy": "location", "level": 3, "codes": ["South"]}]}
RETAIL = {"limits": [*SOUTH["limits"], {"hierarchy": "channel", "level": 1, "codes": ["Retail", "Web"]}]}
ALL: dict[str, Any] = {"limits": []}


def with_app(scenario: Callable[[Api], Awaitable[None]]) -> None:
    async def run() -> None:
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            await scenario(Api(http, app))

    asyncio.run(run())


async def member(tenant: TenantContext, user_id: str, *roles: str, state: str = "active") -> uuid.UUID:
    """A member as the identity worker leaves one."""
    id_ = uuid.uuid4()
    async with runtime(IDENTITY) as (work, _), work.transaction(tenant) as connection:
        await connection.execute(
            text(
                "INSERT INTO tenancy.members (tenant_id, id, user_id, roles, state, expires_at) VALUES "
                "(:tenant, :id, :user, :roles, :state, CASE WHEN :state = 'invited' THEN now() + interval '1 day' END)"
            ),
            {"tenant": tenant.tenant_id, "id": id_, "user": user_id, "roles": list(roles), "state": state},
        )
    return id_


async def ask(  # noqa: PLR0913 - what a request is made of
    api: Api,
    tenant: TenantContext,
    method: str,
    member_id: uuid.UUID,
    body: dict[str, Any] | None = None,
    *,
    roles: tuple[str, ...] = ADMIN,
    match: str | None = "*",
) -> httpx.Response:
    headers = api.caller(tenant, roles) | ({} if match is None or method == "GET" else {"If-Match": match})
    return await api.http.request(method, f"/v1/members/{member_id}/data-scope", json=body, headers=headers)


async def seen_by(api: Api, tenant: TenantContext, user_id: str) -> Any:  # noqa: ANN401
    headers = api.caller(tenant, VIEWER) | {"x-test-user": user_id}
    return (await api.http.get("/v1/me", headers=headers)).json()["data_scope"]


def test_an_admin_sets_and_removes_a_members_scope(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        ana, bia = await member(acme, "ana", "viewer"), await member(acme, "bia", "viewer", state="invited")

        none = await ask(api, acme, "GET", ana)
        assert (none.status_code, none.json(), none.headers["etag"]) == (200, ALL, '"none"')
        first = await ask(api, acme, "PUT", ana, SOUTH, match='"none"')
        assert (first.status_code, first.json()) == (200, SOUTH)
        assert await seen_by(api, acme, "ana") == SOUTH  # from the next request on
        assert await seen_by(api, acme, "bia") == ALL

        same = await ask(api, acme, "PUT", ana, SOUTH, match=first.headers["etag"])
        assert same.headers["etag"] == first.headers["etag"]  # nothing changed
        stale = await ask(api, acme, "PUT", ana, RETAIL, match='"none"')
        assert stale.status_code == 412
        assert (await ask(api, acme, "PUT", ana, RETAIL, match=None)).status_code == 428
        second = await ask(api, acme, "PUT", ana, RETAIL, match=first.headers["etag"])
        assert (await ask(api, acme, "GET", ana)).json() == second.json() == RETAIL

        assert (await ask(api, acme, "PUT", bia, SOUTH)).status_code == 200  # before they accept
        assert (await ask(api, acme, "DELETE", ana)).status_code == 204
        assert (await ask(api, acme, "GET", ana)).json() == await seen_by(api, acme, "ana") == ALL
        assert await seen_by(api, acme, "bia") == SOUTH

    with_app(scenario)


def test_each_change_is_in_the_audit_log(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        ana = await member(acme, "ana", "viewer")
        for method, body in (("PUT", SOUTH), ("PUT", SOUTH), ("PUT", RETAIL), ("DELETE", None), ("DELETE", None)):
            assert (await ask(api, acme, method, ana, body)).status_code in (200, 204)
        async with runtime(API) as (work, _), work.transaction(acme) as connection:
            rows = await connection.execute(
                text("SELECT id::text, set_by FROM tenancy.data_scopes WHERE user_id = 'ana' ORDER BY seq")
            )
            south, retail, removed = [row.id for row in rows if row.set_by == "user-1"]  # what stayed the same: no row
            found = await connection.execute(
                text(
                    "SELECT action, target_type, target_id, details FROM audit.events "
                    "WHERE action LIKE 'member.data_scope%' ORDER BY occurred_at"
                )
            )
            events = [tuple(row) for row in found]
        changed, target = "member.data_scope_changed", ("member", str(ana))
        assert events == [
            (changed, *target, {"scope_before": None, "scope_after": south, "hierarchies": 1, "codes": 1}),
            (changed, *target, {"scope_before": south, "scope_after": retail, "hierarchies": 2, "codes": 3}),
            ("member.data_scope_removed", *target, {"scope_before": retail, "scope_after": removed}),
        ]

    with_app(scenario)


def test_a_scope_of_another_tenant_is_not_seen(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        ana = await member(acme, "ana", "viewer")
        await member(globex, "ana", "viewer")  # one user of both
        assert (await ask(api, acme, "PUT", ana, SOUTH)).status_code == 200
        for method, body in (("GET", None), ("PUT", RETAIL), ("DELETE", None)):
            answer = await ask(api, globex, method, ana, body)
            assert (answer.status_code, answer.json()["code"]) == (404, "member_not_found")
        assert await seen_by(api, globex, "ana") == ALL
        assert await seen_by(api, acme, "ana") == SOUTH

    with_app(scenario)


def test_only_who_manages_users_may_set_one(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        ana = await member(acme, "ana", "viewer")
        for method, body in (("GET", None), ("PUT", SOUTH), ("DELETE", None)):
            answer = await ask(api, acme, method, ana, body, roles=("planning-admin",))
            assert (answer.status_code, answer.json()["code"]) == (403, "forbidden")

    with_app(scenario)


def test_a_tenant_admin_has_no_scope(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        own = await member(acme, "user-1", "tenant-admin")
        other, ana = await member(acme, "zoe", "tenant-admin", "viewer"), await member(acme, "ana", "viewer")
        mine, theirs = [await ask(api, acme, "PUT", one, SOUTH) for one in (own, other)]
        assert (mine.status_code, mine.json()["code"]) == (409, "own_membership")
        assert (theirs.status_code, theirs.json()["code"]) == (409, "member_is_admin")

        assert (await ask(api, acme, "PUT", ana, SOUTH)).status_code == 200
        headers = api.caller(acme, ADMIN) | {"If-Match": "*"}
        promoted = await api.http.put(f"/v1/members/{ana}/roles", json={"roles": list(ADMIN)}, headers=headers)
        assert (promoted.status_code, promoted.json()["code"]) == (409, "member_has_data_scope")

        # The worker has yet to grant this one, and no worker runs here.
        bia = await member(acme, "bia", "viewer")
        asked = await api.http.put(f"/v1/members/{bia}/roles", json={"roles": list(ADMIN)}, headers=headers)
        assert asked.status_code == 202, asked.text
        soon = await ask(api, acme, "PUT", bia, SOUTH)
        assert (soon.status_code, soon.json()["code"]) == (409, "member_is_admin")

    with_app(scenario)


def test_what_is_not_a_scope_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        ana = await member(acme, "ana", "viewer")
        for limits in ([], [*SOUTH["limits"], {"hierarchy": "location", "level": 1, "codes": ["L1"]}]):
            assert (await ask(api, acme, "PUT", ana, {"limits": limits})).status_code == 422
        assert (await ask(api, acme, "GET", ana)).json() == ALL

    with_app(scenario)
