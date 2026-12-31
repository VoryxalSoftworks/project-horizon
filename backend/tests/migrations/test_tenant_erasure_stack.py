"""One tenant is erased from every store and another, with the same codes, keeps everything (issue #462, ADR-0028):
the operator's command against the local stack's PostgreSQL, ClickHouse, MinIO, Keycloak and Temporal, each with a
database, bucket, realm or namespace that this test makes and removes. Run `make up` first."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import secrets
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
import test_cross_tenant_storage as storage
from erasure_support import REFERENCE, Connect, closed, later, rows_of
from minio.credentials import StaticProvider
from minio.minioadmin import MinioAdmin
from pydantic import SecretStr
from temporalio.client import Client
from temporalio.common import SearchAttributePair, TypedSearchAttributes
from test_clickhouse_projections import Serving, serving
from test_tenant_erasure_stores import (  # noqa: F401 - `bucket` is a fixture
    bucket,
    fingerprints,
    purge,
    put,
    put_support_keys,
    versions,
)

from horizon.core.clickhouse import batch_name, provision_tenant, reader_name
from horizon.core.db_roles import ADMIN, OFFBOARD
from horizon.core.platform.key_service import KeyServiceError
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.retention import KEPT_AFTER_ERASURE
from horizon.core.settings import load_settings, local_lake_credentials
from horizon.core.temporal import connect as temporal
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TENANT_ID
from horizon.core.workflows.ending import open_workflows
from horizon.entrypoints import admin as commands
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.infrastructure.certificates import Certificates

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
    original = keycloak_local.realm_file  # the platform's realm too is made from its file, by whoever comes first
    keycloak_local.realm_file = lambda *path: original(*path) if path else file
    root = httpx.Client(base_url=f"{support.KEYCLOAK}/admin/realms", auth=support._AdminToken(), timeout=30)
    try:
        keycloak_local.bootstrap(load_settings())
        yield support
    finally:
        root.delete(f"/{name}")
        root.close()


@pytest.fixture
def audit_bucket(
    monkeypatch: pytest.MonkeyPatch,
    bucket: tuple[ObjectStorage, ObjectStorage],  # noqa: F811
) -> Iterator[ObjectStorage]:
    """A new bucket with Object Lock, which HORIZON_AUDIT_BUCKET names, for the identity of `bucket`. Certificates are
    locked in it for seconds, so that it can be removed."""
    lake_local = _load("lake_local_for_certificates", ROOT / "tools/lake_local.py")
    settings, root = load_settings(local_database_role=ADMIN), local_lake_credentials(ADMIN)
    assert root is not None and settings.s3_endpoint is not None
    admin = bucket[0]
    name = f"erasure-audit-{secrets.token_hex(6)}"
    own = os.environ["HORIZON_S3_ACCESS_KEY"], os.environ["HORIZON_S3_SECRET_KEY"]
    users = MinioAdmin(endpoint=urlsplit(settings.s3_endpoint).netloc, credentials=StaticProvider(*root), secure=False)
    admin._client.create_bucket(Bucket=name, ObjectLockEnabledForBucket=True)
    held = ObjectStorage.from_settings(
        settings.model_copy(
            update={"s3_bucket": name, "s3_access_key": SecretStr(root[0]), "s3_secret_key": SecretStr(root[1])}
        )
    )
    monkeypatch.setenv("HORIZON_AUDIT_BUCKET", name)
    monkeypatch.setattr(
        tenancy, "Certificates", lambda storage, locked_for: Certificates(storage, locked_for=timedelta(seconds=5))
    )
    try:
        lake_local._user(users, name, own, lake_local.policy("certificate", name))
        yield held
    finally:
        time.sleep(6)
        purge(held, "")
        held._client.delete_bucket(Bucket=name)
        users.detach_policy([name], user=own[0])
        users.policy_remove(name)


async def open_one(client: Client, tenant: uuid.UUID) -> None:
    """An open workflow of the tenant, with a sealed input, on a queue that no worker takes from."""
    await client.start_workflow(
        "daily-audit",
        "input",
        id=f"t-{tenant}:daily-audit:{secrets.token_hex(4)}",
        task_queue=f"nobody-{secrets.token_hex(4)}",
        search_attributes=TypedSearchAttributes([SearchAttributePair(TENANT_ID, str(tenant))]),
    )


def refuse_tenant_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """From here on nothing makes or unwraps a data key, as on AWS for the identity of these commands (08 §6)."""

    async def refuse(_self: LocalKeyService, key_ref: str, *_: object) -> None:
        raise KeyServiceError(f"AccessDeniedException: {key_ref}")

    for call in ("generate_data_key", "decrypt_data_key"):
        monkeypatch.setattr(LocalKeyService, call, refuse)


def test_one_tenant_goes_from_every_store_and_another_keeps_everything(
    migrated: str,
    clickhouse_database: str,
    bucket: tuple[ObjectStorage, ObjectStorage],  # noqa: F811
    audit_bucket: ObjectStorage,
    realm: ModuleType,
    connect: Connect,
    monkeypatch: pytest.MonkeyPatch,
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
                "SELECT name FROM system.users WHERE name IN {names:Array(String)} ORDER BY name",
                {"names": [reader_name(globex.tenant_id), batch_name(globex.tenant_id)]},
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
                    await put_support_keys(s, tenant.tenant_id)
                    await put(lake, tenant, *OBJECTS)
                    await open_one(client, tenant.tenant_id)
                tables.append("support_keys")
                while not (await open_workflows(client, acme) and await open_workflows(client, globex)):
                    await asyncio.sleep(0.2)  # Temporal lists them a moment later
                refuse_tenant_keys(monkeypatch)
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

                async def certify() -> tenancy.Certificate:
                    return await commands._certify_tenant(settings, acme.tenant_id, "acme", REFERENCE)

                await later(admin, acme.tenant_id, 8)
                with pytest.raises(tenancy.ErasureRefused, match="old versions, delete markers"):
                    await certify()
                purge(lake, f"tenant={acme.tenant_id}/")  # as the bucket's lifecycle does
                issued = await certify()
                assert (await certify()).sha256 == issued.sha256
                named = await s.clickhouse.query(
                    s.admin,
                    "SELECT name FROM system.users WHERE name IN {names:Array(String)}",
                    {"names": [reader_name(acme.tenant_id), batch_name(acme.tenant_id)]},
                )
                assert named == []
                [(key, version, _)] = versions(audit_bucket, "")
                assert key == f"audit/tenant={acme.tenant_id}/certificate-{issued.sha256}.json"
                assert hashlib.sha256(await audit_bucket.get_version(key, version)).hexdigest() == issued.sha256
                lock = await audit_bucket.retention(key, version)
                assert lock is not None and lock.mode == "COMPLIANCE"
                assert await globex_has(admin, s, tables) == before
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
