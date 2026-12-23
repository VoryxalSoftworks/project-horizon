"""API keys end to end (issue #399, ADR-0024): made, used, limited, listed, revoked and audited through the real API,
on a migrated throwaway database and the local stack.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_feature_flags import with_app
from test_ingestion import new_tenant
from test_upload_routes import Api

from horizon.core.db_roles import ADMIN, API
from horizon.core.http import api_keys
from horizon.core.tenancy import TenantContext
from horizon.modules.identity.domain.keys import MAX_ACTIVE

pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
TENANT_ADMIN = ("tenant-admin",)


async def make(api: Api, tenant: TenantContext, *permissions: str, **more: object) -> dict[str, Any]:
    body = {"name": "erp", "permissions": permissions or ("data.read",), **more}
    response = await api.http.post("/v1/api-keys", json=body, headers=api.caller(tenant, TENANT_ADMIN))
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()  # type: ignore[no-any-return]


def bearing(key: dict[str, Any] | str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key if isinstance(key, str) else key['key']}"}


def test_a_key_acts_for_its_own_tenant_with_its_own_permissions_only(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        reader, writer = await make(api, acme), await make(api, acme, "data.read", "data.ingest")
        item = {"item_code": "A", "description": "Anvil", "uom": "UN"}

        me = (await api.http.get("/v1/me", headers=bearing(reader))).json()
        assert (me["tenant"]["id"], me["user_id"]) == (str(acme.tenant_id), reader["id"])
        assert (me["roles"], me["permissions"]) == ([], ["data.read"])

        refused = await api.http.post("/v1/items", json=item, headers=bearing(reader))
        assert (refused.status_code, refused.json()["code"]) == (403, "forbidden")
        assert (await api.http.post("/v1/items", json=item, headers=bearing(writer))).status_code == 201
        for path in ("/v1/api-keys", "/v1/audit-events", "/v1/usage"):
            assert (await api.http.get(path, headers=bearing(writer))).status_code == 403, path

        theirs = await make(api, globex)
        own = await api.http.get("/v1/items", headers=bearing(reader))
        other = await api.http.get("/v1/items", headers=bearing(theirs))
        assert ([i["item_code"] for i in own.json()["items"]], other.json()["items"]) == (["A"], [])

        # A key rewritten to name the other tenant is no key of that tenant's.
        forged = reader["key"].replace(acme.tenant_id.hex, globex.tenant_id.hex)
        assert (await api.http.get("/v1/items", headers=bearing(forged))).status_code == 401

    with_app(scenario)


def test_only_a_tenant_admin_manages_keys(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        key = await make(api, acme)
        planner = api.caller(acme, ("planning-admin",))
        body = {"name": "erp", "permissions": ["data.read"]}
        assert (await api.http.post("/v1/api-keys", json=body, headers=planner)).status_code == 403
        assert (await api.http.get("/v1/api-keys", headers=planner)).status_code == 403
        assert (await api.http.delete(f"/v1/api-keys/{key['id']}", headers=planner)).status_code == 403

        theirs = api.caller(globex, TENANT_ADMIN)
        assert (await api.http.get("/v1/api-keys", headers=theirs)).json()["items"] == []
        missing = await api.http.delete(f"/v1/api-keys/{key['id']}", headers=theirs)
        assert (missing.status_code, missing.json()["code"]) == (404, "api_key_not_found")
        assert (await api.http.get("/v1/me", headers=bearing(key))).status_code == 200

        for wrong in (
            {"permissions": ["users.manage"]},
            {"permissions": []},
            {"expires_in_days": 366},
            {"expires_in_days": 0},
        ):
            answer = await api.http.post("/v1/api-keys", json=body | wrong, headers=api.caller(acme, TENANT_ADMIN))
            assert answer.status_code == 422, wrong

    with_app(scenario)


def test_a_key_is_shown_once_and_only_its_hash_is_stored(
    migrated: str, connect: Connect, tenants: list[TenantContext], caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        with caplog.at_level(logging.DEBUG):
            key = await make(api, acme)
            await api.http.get("/v1/items", headers=bearing(key))
            await api.http.get("/v1/items", headers=bearing(key["key"][:-1] + "a"))
        secret = key["key"].rsplit("_", 1)[1]
        assert secret not in caplog.text and key["key"] not in caplog.text
        assert not any(secret in str(vars(record)) for record in caplog.records)

        listed = await api.http.get("/v1/api-keys", headers=api.caller(acme, TENANT_ADMIN))
        assert listed.json()["items"] == [{name: value for name, value in key.items() if name != "key"}]
        assert secret not in listed.text

        admin = await connect(ADMIN, migrated)
        try:
            row = await admin.fetchrow("SELECT * FROM identity.api_keys")
            assert row["secret_sha256"] == hashlib.sha256(secret.encode()).digest()
            assert (row["expires_at"] - row["created_at"]).days == 365
            stored = await admin.fetchval("SELECT string_agg(k::text, '') FROM identity.api_keys k")
            stored += await admin.fetchval("SELECT string_agg(e::text, '') FROM audit.events e")
            assert secret not in stored
        finally:
            await admin.close()

    with_app(scenario)


def test_a_revoked_key_stops_and_what_keys_do_is_audited(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_keys, "REMEMBER", 0.0)  # the time itself: tests/core/http/test_api_keys.py

    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        admin = api.caller(acme, TENANT_ADMIN)
        key = await make(api, acme, "data.ingest")
        item = {"item_code": "A", "description": "Anvil", "uom": "UN"}
        assert (await api.http.post("/v1/items", json=item, headers=bearing(key))).status_code == 201
        for _ in range(2):  # again changes nothing
            assert (await api.http.delete(f"/v1/api-keys/{key['id']}", headers=admin)).status_code == 204
        refused = await api.http.get("/v1/me", headers=bearing(key))
        unknown = await api.http.get("/v1/me", headers=bearing(str(api_keys.ApiKey.new(uuid.uuid4(), uuid.uuid4()))))
        for answer in (refused, unknown):
            assert (answer.status_code, answer.json()["code"]) == (401, "unauthenticated")
            assert answer.headers["www-authenticate"] == 'Bearer error="invalid_token"'
        assert refused.json()["detail"] == unknown.json()["detail"]

        events = (await api.http.get("/v1/audit-events", headers=admin)).json()["items"]
        events = [event for event in events if event["actor_type"] != "operator"]  # the tenant's creation
        assert [(e["action"], e["actor_type"], e["actor_id"]) for e in reversed(events)] == [
            ("api_key.created", "user", "user-1"),
            ("master_data.created", "api_key", key["id"]),
            ("api_key.revoked", "user", "user-1"),
        ]
        assert events[-1]["target_id"] == key["id"]
        assert events[-1]["details"]["permissions"] == "data.ingest"

    with_app(scenario)


def test_a_tenant_has_a_bounded_number_of_working_keys(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        made = [await make(api, acme) for _ in range(MAX_ACTIVE)]
        body, admin = {"name": "one more", "permissions": ["data.read"]}, api.caller(acme, TENANT_ADMIN)
        full = await api.http.post("/v1/api-keys", json=body, headers=admin)
        assert (full.status_code, full.json()["code"]) == (409, "api_key_limit_reached")
        await make(api, globex)  # another tenant's keys do not count

        await api.http.delete(f"/v1/api-keys/{made[0]['id']}", headers=admin)
        assert (await api.http.post("/v1/api-keys", json=body, headers=admin)).status_code == 201

    with_app(scenario)


def test_a_key_reaches_no_trace_and_no_error(
    migrated: str, tenants: list[TenantContext], spans: InMemorySpanExporter
) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        key = await make(api, acme)
        secret = key["key"].rsplit("_", 1)[1]
        wrong = key["key"][:-4] + "aaaa"
        errors = [
            await api.http.post("/v1/items", json={}, headers=bearing(key)),  # 403
            await api.http.get("/v1/items", params={"limit": "x"}, headers=bearing(key)),  # 422
            await api.http.get("/v1/items", headers=bearing(wrong)),  # 401
        ]
        assert [error.status_code for error in errors] == [403, 422, 401]
        finished = spans.get_finished_spans()
        assert "key_secret" in {(span.attributes or {}).get("auth.reason") for span in finished}
        traced = " ".join(span.to_json() for span in finished)
        for text in (traced, *(f"{error.text} {error.headers}" for error in errors)):
            assert secret not in text and wrong.rsplit("_", 1)[1] not in text and "hzk_" not in text

    with_app(scenario)


def test_the_api_may_change_nothing_of_a_key_but_its_revocation(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        await make(api, acme)
        connection = await connect(API, migrated)
        try:
            await connection.execute("SELECT set_config('app.tenant_id', $1, false)", str(acme.tenant_id))
            for change in (
                "UPDATE identity.api_keys SET permissions = '{data.ingest}'",
                "UPDATE identity.api_keys SET expires_at = expires_at + interval '1 day'",
                "DELETE FROM identity.api_keys",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await connection.execute(change)
            assert await connection.execute("UPDATE identity.api_keys SET revoked_at = now()") == "UPDATE 1"
            with pytest.raises(asyncpg.RestrictViolationError):  # a revocation is final
                await connection.execute("UPDATE identity.api_keys SET revoked_at = NULL")
        finally:
            await connection.close()

    with_app(scenario)
