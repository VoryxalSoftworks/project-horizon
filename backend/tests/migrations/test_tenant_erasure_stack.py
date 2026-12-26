"""One tenant is erased from every store and another, with the same codes, keeps everything (issue #462, ADR-0028):
the operator's command against the local stack's PostgreSQL, ClickHouse, MinIO, Keycloak and Temporal, each with a
database, bucket, realm or namespace that this test makes and removes. Run `make up` first."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import secrets
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import asyncpg
import httpx
import pytest
import test_cross_tenant_storage as storage
from erasure_support import REFERENCE, Connect, closed, rows_of
from temporalio.client import Client
from temporalio.common import SearchAttributePair, TypedSearchAttributes
from test_clickhouse_projections import Serving, serving
from test_tenant_erasure_stores import bucket, fingerprints, put, versions  # noqa: F401 - `bucket` is a fixture

from horizon.core.clickhouse import provision_tenant
from horizon.core.db_roles import ADMIN, OFFBOARD
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.retention import KEPT_AFTER_ERASURE
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as temporal
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TENANT_ID
from horizon.core.workflows.ending import open_workflows
from horizon.entrypoints import admin as commands
from horizon.modules.tenancy import api as tenancy

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[3]
OBJECTS = ("raw/a/part-0.parquet", "curated/a/x", "outputs/forecast_runs/run=1/x", "uploads/1/file.csv", "exports/1/x")


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # its dataclasses look their module up
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def realm(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """`keycloak_support` on a new realm made from the realm file, which HORIZON_OIDC_ISSUER then names."""
    support = _load("keycloak_support_for_erasure", ROOT / "backend/tests/core/http/keycloak_support.py")
    keycloak_local = _load("keycloak_local_for_erasure", ROOT / "tools/keycloak_local.py")
    name = f"erasure-{secrets.token_hex(4)}"
    text = json.dumps(support.realm_file()).replace('"realm": "horizon"', f'"realm": "{name}"')
    text = text.replace("default-roles-horizon", f"default-roles-{name}")
    for fixed in set(re.findall(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", text)):  # taken by the realm `horizon`
        text = text.replace(fixed, str(uuid.uuid4()))
    file = json.loads(text)
    support.REALM, support.ISSUER = name, f"{support.KEYCLOAK}/realms/{name}"
    monkeypatch.setenv("HORIZON_OIDC_ISSUER", support.ISSUER)
    keycloak_local.realm_file = lambda: file
    root = httpx.Client(base_url=f"{support.KEYCLOAK}/admin/realms", auth=support._AdminToken(), timeout=30)
    try:
        keycloak_local.bootstrap(load_settings())
        yield support
    finally:
        root.delete(f"/{name}")
        root.close()


async def open_one(client: Client, tenant: uuid.UUID) -> None:
    """An open workflow of the tenant, on a queue that no worker takes from."""
    await client.start_workflow(
        "daily-audit",
        id=f"t-{tenant}:daily-audit:{secrets.token_hex(4)}",
        task_queue=f"nobody-{secrets.token_hex(4)}",
        search_attributes=TypedSearchAttributes([SearchAttributePair(TENANT_ID, str(tenant))]),
    )


def test_one_tenant_goes_from_every_store_and_another_keeps_everything(
    migrated: str,
    clickhouse_database: str,
    bucket: tuple[ObjectStorage, ObjectStorage],  # noqa: F811
    realm: ModuleType,
    connect: Connect,
) -> None:
    lake, _ = bucket
    acme, globex = TenantContext(storage.ACME), TenantContext(storage.GLOBEX)
    keycloak: Any = realm.Admin()
    mine, theirs, closed_too = (
        keycloak.organization(each) for each in (acme.tenant_id, globex.tenant_id, uuid.uuid4())
    )
    only_mine = keycloak.user(mine, tenant_id=acme.tenant_id)
    of_both = keycloak.user(mine, theirs)
    of_a_closed_one = keycloak.user(mine, closed_too)  # which may be reopened
    outsider = keycloak.user(theirs, tenant_id=globex.tenant_id)

    async def globex_has(admin: asyncpg.Connection, s: Serving, tables: list[str]) -> dict[str, object]:
        return {
            "rows": await rows_of(admin, globex.tenant_id),
            "clickhouse": await fingerprints(s, tables, globex),
            "users": await s.clickhouse.query(
                s.admin,
                "SELECT name FROM system.users WHERE name LIKE {like:String} ORDER BY name",
                {"like": f"%{str(globex.tenant_id).replace('-', '%')}%"},
            ),
            "objects": versions(lake, f"tenant={globex.tenant_id}/"),
            "organization": keycloak.get(f"/organizations/{theirs}"),
            "members": sorted(each["id"] for each in keycloak.get(f"/organizations/{theirs}/members")),
        }

    async def directory(work: Callable[[tenancy.KeycloakOrganizations], Awaitable[None]]) -> None:
        async with httpx.AsyncClient(timeout=10) as http:
            await work(tenancy.KeycloakOrganizations.from_settings(load_settings(), http))

    async def scenario() -> None:
        admin = await connect(ADMIN, migrated)
        client = await temporal(load_settings())
        try:
            async with serving() as s:
                await storage.populate(admin)
                closing = await closed(admin, acme.tenant_id, "acme")
                tables = [each for each in await storage.serving_tables(s, clickhouse_database) if "_all" not in each]
                for tenant in (acme, globex):
                    await provision_tenant(s.clickhouse, s.admin, s.identities, tenant.tenant_id)
                    for table in tables:
                        batch = await s.identities.batch(tenant.tenant_id)
                        assert await storage.writes(s, table, batch, tenant.tenant_id)
                    await put(lake, tenant, *OBJECTS)
                    await open_one(client, tenant.tenant_id)
                while not (await open_workflows(client, acme) and await open_workflows(client, globex)):
                    await asyncio.sleep(0.2)  # Temporal lists them a moment later
                settings = load_settings(local_database_role=OFFBOARD)

                still_enabled = await commands._preview_erasure(settings, acme.tenant_id)
                assert any("tenant-close again" in each for each in still_enabled.refusals), still_enabled.refusals
                for organization in (mine, closed_too):
                    await directory(lambda d, o=organization: d.enable_organization(o, enabled=False))  # type: ignore[misc]
                before = await globex_has(admin, s, tables)

                found = await commands._preview_erasure(settings, acme.tenant_id)
                assert found.refusals == ()
                assert found.held["identity_provider"] == {"organizations": 1, "users": 1, "users_of_other_tenants": 2}
                assert set(found.held["clickhouse"]) == set(tables)
                assert set(found.held["lake"]) == {name.split("/")[0] for name in OBJECTS}
                assert all(count for name, count in found.held["postgresql"].items() if name not in KEPT_AFTER_ERASURE)

                done = await commands._erase_tenant(settings, acme.tenant_id, "acme", REFERENCE, closing)
                assert done.erasure.erased_at is not None
                assert done.now["workflows"] == 1 and done.now["lake"] == len(OBJECTS)

                assert await globex_has(admin, s, tables) == before
                assert len(await open_workflows(client, globex)) == 1
                assert await open_workflows(client, acme) == []
                left = {name for name, rows in (await rows_of(admin, acme.tenant_id)).items() if rows}
                assert left == {*KEPT_AFTER_ERASURE, "tenancy.tenants"} - {"tenancy.retention_holds"}
                assert not [each for each in versions(lake, f"tenant={acme.tenant_id}/") if each[2]]  # none is current
                again = await commands._erase_tenant(settings, acme.tenant_id, "acme", REFERENCE, closing)
                assert again.now == {}
        finally:
            await admin.close()

    try:
        asyncio.run(scenario())
        assert keycloak.get(f"/organizations/{mine}") is None
        assert keycloak.get(f"/users/{only_mine.id}") is None
        for user, organization in ((of_both, theirs), (of_a_closed_one, closed_too)):
            assert keycloak.get(f"/users/{user.id}") is not None
            assert [each["id"] for each in keycloak.get(f"/organizations/{organization}/members")].count(user.id) == 1
        for user in (outsider, of_both):
            assert realm.browser_login(user).tokens is not None
    finally:
        keycloak.close()
