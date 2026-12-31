"""The credential of a company's directory (issue #134, ADR-0033): an API key with `scim.provision` and nothing else, on
the real API and a migrated throwaway database.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from scim_support import Company, with_companies
from sqlalchemy import text
from test_ingestion import runtime
from test_me import signed_in

from horizon.core.db_roles import API
from horizon.core.http import api_keys
from horizon.core.http.scim import ERROR_SCHEMA, PREFIX, SCIM_JSON
from horizon.core.permissions import MATRIX
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


def bearing(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_the_key_reaches_scim_and_nothing_else(migrated: str, tenants: list[TenantContext]) -> None:
    """Every route of the API, asked with the key: only `GET /v1/me` and SCIM's do not refuse it."""

    async def scenario(acme: Company, _: Company) -> None:
        assert (await acme.call("GET", "/Users")).status_code == 200
        me = (await acme.http.get("/v1/me", headers=bearing(acme.key))).json()
        assert (me["tenant"]["id"], me["roles"], me["permissions"]) == (
            str(acme.context.tenant_id),
            [],
            ["scim.provision"],
        )
        let_in = set()
        for route in iter_route_contexts(create_app().routes):
            path = route.path or ""
            if not isinstance(route.original_route, APIRoute) or not path.startswith("/v1/") or PREFIX in path:
                continue
            for name in route.dependant.path_params:
                path = path.replace(f"{{{name.name}}}", "00000000-0000-4000-8000-000000000000")
            for method in route.methods or ():
                headers = bearing(acme.key) | {"If-Match": "*"}
                answer = await acme.http.request(method, path, json={}, headers=headers)
                if answer.status_code != 403:
                    let_in.add(f"{method} {path} {answer.status_code}")
        # A key has no invitation to accept. The language is refused to every key once its body is right.
        assert let_in == {"GET /v1/me 200", "POST /v1/invitations:accept 404", "PUT /v1/me/locale 422"}
        locale = await acme.http.put("/v1/me/locale", json={"locale": "en"}, headers=bearing(acme.key))
        assert locale.status_code == 403

    with_companies(tenants, scenario)


def test_nobody_else_reaches_scim(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        everybody = signed_in(acme.context, "user-ana", "Ana", *MATRIX)
        reader = (await acme.make_key("data.read", "data.ingest")).json()["key"]
        forged = acme.key.replace(acme.context.tenant_id.hex, globex.context.tenant_id.hex)
        for headers, status in ((everybody, 403), (bearing(reader), 403), (bearing(forged), 401), ({}, 401)):
            if headers:
                answer = await acme.http.get(f"{PREFIX}/Users", headers=headers)
                assert (answer.status_code, answer.headers["content-type"]) == (status, SCIM_JSON)
                assert (answer.json()["schemas"], answer.json()["status"]) == ([ERROR_SCHEMA], str(status))
        assert "Bearer" in (await acme.http.get(f"{PREFIX}/Users", headers=bearing("x"))).headers["www-authenticate"]

        ana = await acme.add("ana")
        path = f"/Users/{ana['id']}"
        for method, body in (("GET", None), ("PUT", {"userName": globex.address("x")}), ("DELETE", None)):
            assert (await globex.call(method, path, body)).status_code == 404
        assert (await globex.patch(ana, {"op": "replace", "path": "active", "value": False})).status_code == 404
        assert (await globex.call("GET", "/Users", filter=f'id eq "{ana["id"]}"')).json()["totalResults"] == 0
        assert await acme.reads_active(ana)

    with_companies(tenants, scenario)


def test_who_makes_a_key_and_what_goes_with_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        assert (await acme.make_key(roles=("planning-admin",))).status_code == 403
        mixed: Any = await acme.make_key("scim.provision", "data.read")
        assert (mixed.status_code, mixed.json()["code"]) == (422, "invalid_api_key")
        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            with pytest.raises(Exception, match="api_keys_permissions_check"):  # the database refuses it too
                await connection.execute(
                    text(
                        "INSERT INTO identity.api_keys (tenant_id, id, name, secret_sha256, permissions, created_by, "
                        "expires_at) VALUES (:tenant, gen_random_uuid(), 'x', sha256('x'), "
                        "'{scim.provision,data.read}', 'x', now() + interval '1 day')"
                    ),
                    {"tenant": acme.context.tenant_id},
                )

    with_companies(tenants, scenario)


def test_a_key_replaces_another_without_a_gap(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        old = acme.key
        new = await acme.make_key()
        third = await acme.make_key()
        assert (third.status_code, third.json()["code"]) == (409, "api_key_limit_reached")
        assert (await acme.make_key("data.read")).status_code == 201  # the others have their own limit
        for key in (old, new.json()["key"]):
            assert (await acme.http.get(f"{PREFIX}/Users", headers=bearing(key))).status_code == 200
        listed = (await acme.http.get("/v1/api-keys", headers=signed_in(acme.context, "a", "A", "tenant-admin"))).json()
        first = min(each["id"] for each in listed["items"])
        admin = signed_in(acme.context, "user-admin", "Admin", "tenant-admin")
        assert (await acme.http.delete(f"/v1/api-keys/{first}", headers=admin)).status_code == 204
        assert (await acme.make_key()).status_code == 201

    with_companies(tenants, scenario)


def test_a_revoked_or_ended_key_stops(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_keys, "REMEMBER", 0.05)

    async def scenario(acme: Company, globex: Company) -> None:
        for company in (acme, globex):
            assert (await company.call("GET", "/Users")).status_code == 200
        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            await connection.execute(text("UPDATE identity.api_keys SET revoked_at = now()"))
        time.sleep(0.1)
        assert (await acme.call("GET", "/Users")).status_code == 401
        assert (await globex.call("GET", "/Users")).status_code == 200

        a_year_on = time.time() + 366 * 86_400
        monkeypatch.setattr(globex.http._transport.app.state.key_verifier, "_clock", lambda: a_year_on)  # type: ignore[attr-defined]
        time.sleep(0.1)
        assert (await globex.call("GET", "/Users")).status_code == 401

    with_companies(tenants, scenario)


async def last_used(company: Company) -> Any:
    async with runtime(API) as (api, _), api.transaction(company.context) as connection:
        query = text("SELECT last_used_at FROM identity.api_keys WHERE permissions = '{scim.provision}'")
        return (await connection.execute(query)).scalar_one()


def test_a_call_is_recorded_at_most_once_a_minute(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_keys, "REMEMBER", 0.0)  # each request asks the database

    async def scenario(acme: Company, globex: Company) -> None:
        reader = (await acme.make_key("data.read")).json()
        assert await last_used(acme) is None
        await acme.call("GET", "/Users")
        first = await last_used(acme)
        assert first is not None
        await acme.call("GET", "/Users")
        assert await last_used(acme) == first
        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            await connection.execute(text("UPDATE identity.api_keys SET last_used_at = now() - interval '2 minutes'"))
        await acme.call("GET", "/Users")
        assert await last_used(acme) >= first
        assert await last_used(globex) is None

        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            await connection.execute(text("UPDATE identity.api_keys SET last_used_at = NULL"))
        assert (await acme.http.get("/v1/me", headers=bearing(reader["key"]))).status_code == 200
        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            used = await connection.execute(text("SELECT count(last_used_at) FROM identity.api_keys"))
            assert used.scalar_one() == 0  # only the directory's key

    with_companies(tenants, scenario)


def test_a_refused_key_records_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        wrong = acme.key[:-52] + "a" * 52
        assert (await acme.http.get(f"{PREFIX}/Users", headers=bearing(wrong))).status_code == 401
        assert await last_used(acme) is None

    with_companies(tenants, scenario)


def test_a_call_goes_on_while_its_key_is_locked(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            await connection.execute(text("SELECT 1 FROM identity.api_keys FOR UPDATE"))
            assert (await acme.call("GET", "/Users")).status_code == 200
        assert await last_used(acme) is None

    with_companies(tenants, scenario)
