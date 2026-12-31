"""Erasing a tenant's rows of ClickHouse and its objects of the lake (issue #462, ADR-0028), beside a tenant with the
same codes, in a throwaway ClickHouse database and a throwaway bucket with its own identity. Run `make up` first."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import secrets
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from minio.credentials import StaticProvider
from minio.minioadmin import MinioAdmin
from test_clickhouse_projections import Serving, run_with_serving
from test_cross_tenant_storage import serving_tables, writes

from horizon.core import clickhouse_erasure, lake_erasure
from horizon.core.clickhouse import ClickHouseError, identifier
from horizon.core.db_roles import ADMIN
from horizon.core.lake import InvalidLakePath
from horizon.core.platform.object_storage import ListedObject, ListingPage, ObjectStorage, ObjectStorageError
from horizon.core.settings import load_settings, local_lake_credentials
from horizon.core.tenancy import TenantContext

pytestmark = pytest.mark.integration


class Pieces:
    """Counts the pieces erased, and stops the erasure before the one after `most`."""

    def __init__(self, most: int = 1_000_000) -> None:
        self.most, self.begun = most, 0

    async def __call__(self) -> None:
        if self.begun == self.most:
            raise InterruptedError
        self.begun += 1


# ---- ClickHouse ------------------------------------------------------------------------------------------- #


async def put_support_keys(s: Serving, tenant: uuid.UUID) -> None:
    """Three rows of the one table that no user of a tenant writes."""
    await s.clickhouse.execute(
        s.admin,
        "INSERT INTO support_keys (tenant_id, access_id, key_hash, valid_until) "
        "SELECT {t:UUID}, generateUUIDv4(), toString(number), now64(3) + toIntervalHour(4) FROM numbers(3)",
        {"t": tenant},
    )


async def filled(s: Serving, database: str) -> tuple[TenantContext, TenantContext, list[str]]:
    """Two tenants with three rows each in every table that holds any."""
    acme, globex = await s.tenant(), await s.tenant()
    tables = [table for table in await serving_tables(s, database) if not table.endswith("_all")]
    for table in tables:
        for tenant in (acme, globex, acme, globex, globex, acme):
            assert await writes(s, table, await s.identities.batch(tenant), tenant)
    for tenant in (acme, globex):
        await put_support_keys(s, tenant)
    return TenantContext(acme), TenantContext(globex), [*tables, "support_keys"]


async def fingerprints(s: Serving, tables: list[str], tenant: TenantContext) -> dict[str, dict[str, object]]:
    """The number of the tenant's rows in each table, marked ones too, and a hash of all their values."""
    return {
        table: (
            await s.clickhouse.query(
                s.admin,
                f"SELECT count() AS n, sum(cityHash64(*)) AS h FROM {identifier(table)} "  # noqa: S608 - the catalog
                "WHERE tenant_id = {t:UUID} SETTINGS apply_deleted_mask = 0",
                {"t": tenant.tenant_id},
            )
        )[0]
        for table in tables
    }


def test_the_rows_of_one_tenant_go_from_every_table_and_the_disk(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, globex, tables = await filled(s, clickhouse_database)
        theirs = await fingerprints(s, tables, globex)
        await clickhouse_erasure.check_sight(s.clickhouse, s.admin, s.identities, acme)
        assert set(await clickhouse_erasure.count_rows(s.clickhouse, s.admin, acme)) == set(tables)

        stopped = Pieces(most=2)
        with pytest.raises(InterruptedError):
            await clickhouse_erasure.erase_rows(s.clickhouse, s.admin, acme, stopped)
        left = await clickhouse_erasure.count_rows(s.clickhouse, s.admin, acme)
        assert sum(rows == 0 for rows in left.values()) == 2
        pieces = Pieces()
        erased = await clickhouse_erasure.erase_rows(s.clickhouse, s.admin, acme, pieces)
        assert set(erased) == {table for table, rows in left.items() if rows}
        assert pieces.begun == len(erased) == len(tables) - 2

        assert not any((await clickhouse_erasure.count_rows(s.clickhouse, s.admin, acme)).values())
        assert await fingerprints(s, tables, globex) == theirs
        assert await clickhouse_erasure.erase_rows(s.clickhouse, s.admin, acme, Pieces(0)) == {}  # again: nothing
        [marked] = await s.clickhouse.query(
            s.admin,
            "SELECT count() AS n FROM system.parts WHERE database = {db:String} AND active AND has_lightweight_delete",
            {"db": clickhouse_database},
        )
        assert int(str(marked["n"])) == 0

    run_with_serving(scenario)


def test_rows_that_a_delete_only_marked_are_still_found(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, _, _ = await filled(s, clickhouse_database)
        await s.clickhouse.execute(s.admin, "DELETE FROM forecast WHERE tenant_id = {t:UUID}", {"t": acme.tenant_id})
        assert await s.count(acme.tenant_id, "SELECT count() AS n FROM forecast") == 0
        assert (await clickhouse_erasure.count_rows(s.clickhouse, s.admin, acme))["forecast"] > 0

    run_with_serving(scenario)


def test_a_new_table_is_erased_and_one_of_an_unknown_kind_is_refused(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, _, _ = await filled(s, clickhouse_database)
        make = "CREATE TABLE {name} (tenant_id UUID, n UInt8) ENGINE = {engine}"
        await s.clickhouse.execute(s.admin, make.format(name="newest", engine="MergeTree ORDER BY tenant_id"))
        await s.clickhouse.execute(s.admin, "INSERT INTO newest VALUES ({t:UUID}, 1)", {"t": acme.tenant_id})
        assert (await clickhouse_erasure.erase_rows(s.clickhouse, s.admin, acme, Pieces()))["newest"] == 1

        for bad in (
            make.format(name="odd", engine="Log"),
            "CREATE TABLE odd (tenant String) ENGINE = MergeTree ORDER BY tenant",
            "CREATE TABLE odd (tenant_id String) ENGINE = MergeTree ORDER BY tenant_id",
        ):
            await s.clickhouse.execute(s.admin, bad)
            with pytest.raises(clickhouse_erasure.UnknownTable, match="odd"):
                await clickhouse_erasure.erase_rows(s.clickhouse, s.admin, acme, Pieces())
            await s.clickhouse.execute(s.admin, "DROP TABLE odd")

    run_with_serving(scenario)


def test_no_load_of_the_tenant_can_write_any_more(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, globex = await s.tenant(), await s.tenant()
        for _ in range(2):  # safe to repeat
            await clickhouse_erasure.end_loads(s.clickhouse, s.admin, TenantContext(acme))
        assert not await writes(s, "forecast", await s.identities.batch(acme), acme)
        assert await writes(s, "forecast", await s.identities.batch(globex), globex)
        assert await s.count(acme, "SELECT count() AS n FROM forecast") == 0  # its reader is still there

    run_with_serving(scenario)


def test_an_administrator_that_sees_no_rows_is_refused(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        acme, _, _ = await filled(s, clickhouse_database)
        policy = f"hide_{clickhouse_database} ON {clickhouse_database}.forecast"
        await s.clickhouse.execute(s.admin, f"CREATE ROW POLICY {policy} USING 0 AS restrictive TO {s.admin.user}")
        try:
            with pytest.raises(ClickHouseError, match="does not see the rows of forecast"):
                await clickhouse_erasure.check_sight(s.clickhouse, s.admin, s.identities, acme)
        finally:
            await s.clickhouse.execute(s.admin, f"DROP ROW POLICY {policy}")

    run_with_serving(scenario)


# ---- the lake --------------------------------------------------------------------------------------------- #


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch, local_lake: None) -> Iterator[tuple[ObjectStorage, ObjectStorage]]:
    """A new versioned bucket, as the administrator and as an identity with the policy of the job that erases."""
    path = Path(__file__).resolve().parents[3] / "tools/lake_local.py"
    spec = importlib.util.spec_from_file_location("lake_local_for_erasure", path)
    assert spec and spec.loader
    lake_local = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lake_local)

    name, user, secret = f"erasure-{secrets.token_hex(6)}", f"erasure-{secrets.token_hex(6)}", secrets.token_hex(16)
    monkeypatch.setenv("HORIZON_S3_BUCKET", name)
    settings = load_settings(local_database_role=ADMIN)
    root = local_lake_credentials(ADMIN)
    assert root is not None and settings.s3_endpoint is not None
    admin = ObjectStorage.from_settings(settings)
    users = MinioAdmin(endpoint=urlsplit(settings.s3_endpoint).netloc, credentials=StaticProvider(*root), secure=False)
    admin._client.create_bucket(Bucket=name)
    admin._client.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    try:
        lake_local._user(users, user, (user, secret), lake_local.policy("offboard", name))
        monkeypatch.setenv("HORIZON_S3_ACCESS_KEY", user)
        monkeypatch.setenv("HORIZON_S3_SECRET_KEY", secret)
        yield admin, ObjectStorage.from_settings(load_settings(local_database_role=ADMIN))
    finally:
        users.user_remove(user)
        users.policy_remove(user)
        purge(admin, "")
        admin._client.delete_bucket(Bucket=name)


def purge(admin: ObjectStorage, prefix: str) -> None:
    """Remove every version and marker, as the bucket's lifecycle does later."""
    for page in admin._client.get_paginator("list_object_versions").paginate(Bucket=admin.bucket, Prefix=prefix):
        for each in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
            admin._client.delete_object(Bucket=admin.bucket, Key=each["Key"], VersionId=each["VersionId"])


def versions(admin: ObjectStorage, prefix: str) -> set[tuple[str, str, bool]]:
    """Every version under the prefix: its key, its id, and whether it is the current one."""
    listing: Any = admin._client.list_object_versions(Bucket=admin.bucket, Prefix=prefix)
    return {(each["Key"], each["VersionId"], each["IsLatest"]) for each in listing.get("Versions", [])}


async def put(admin: ObjectStorage, tenant: TenantContext, *names: str) -> None:
    for name in names:
        key = f"tenant={tenant.tenant_id}/{name}"
        await admin.put(key, io.BytesIO(b"synthetic"), tags={}, content_type="text/plain")


NAMES = ("raw/a/part-0.parquet", "curated/a/x", "outputs/forecast_runs/run=1/x", "uploads/1/Ação é.csv", "newest/x")


def test_the_objects_of_one_tenant_go_and_no_other_s(bucket: tuple[ObjectStorage, ObjectStorage]) -> None:
    admin, job = bucket
    acme, globex = TenantContext(uuid.uuid4()), TenantContext(uuid.uuid4())

    async def scenario() -> None:
        await put(admin, acme, *NAMES)
        await put(admin, globex, *NAMES)
        await put(admin, globex, NAMES[0])  # a second version
        shared = [f"models/{acme.tenant_id}/w", f"tenant={acme.tenant_id}x/raw/a"]
        for key in shared:
            await admin.put(key, io.BytesIO(b"x"), tags={}, content_type="text/plain")
        before = versions(admin, "") - versions(admin, f"tenant={acme.tenant_id}/")

        held = await lake_erasure.count_objects(job, acme)
        assert held["raw"] == {"objects": 1, "bytes": 9} and set(held) == {name.split("/")[0] for name in NAMES}
        with pytest.raises(InterruptedError):
            await lake_erasure.erase_objects(job, acme, Pieces(0))
        assert await lake_erasure.count_objects(job, acme) == held
        assert await lake_erasure.erase_objects(job, acme, Pieces()) == len(NAMES)
        assert await lake_erasure.count_objects(job, acme) == {}
        assert await lake_erasure.erase_objects(job, acme, Pieces(0)) == 0

        assert versions(admin, "") - versions(admin, f"tenant={acme.tenant_id}/") == before

    asyncio.run(scenario())


def test_more_objects_than_one_page_go_a_page_at_a_time(
    bucket: tuple[ObjectStorage, ObjectStorage], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, job = bucket
    acme = TenantContext(uuid.uuid4())
    listing = job._client.list_objects_v2
    monkeypatch.setattr(job._client, "list_objects_v2", lambda **asked: listing(**{**asked, "MaxKeys": 3}))

    async def scenario() -> None:
        await put(admin, acme, *(f"raw/{number}" for number in range(8)))
        pieces = Pieces(1)
        with pytest.raises(InterruptedError):
            await lake_erasure.erase_objects(job, acme, pieces)
        assert (await lake_erasure.count_objects(job, acme))["raw"]["objects"] == 5
        assert await lake_erasure.erase_objects(job, acme, Pieces()) == 5

    asyncio.run(scenario())


def test_an_empty_page_is_not_the_end_of_a_listing() -> None:
    acme = TenantContext(uuid.uuid4())

    class Sparse:
        """Pages as S3 may answer them: some with nothing, and more to come."""

        deleted: tuple[str, ...] = ()

        async def page(self, prefix: str, more: str | None) -> ListingPage:
            at = int(more or 0)
            found = [ListedObject(f"{prefix}raw/{at}", 1)] if at % 2 else []
            return ListingPage(found, str(at + 1) if at < 5 else None)

        async def delete_many(self, keys: list[str]) -> None:
            self.deleted += tuple(keys)

    store = Sparse()
    assert asyncio.run(lake_erasure.erase_objects(store, acme, Pieces())) == 3  # type: ignore[arg-type]
    assert [key[-5:] for key in store.deleted] == ["raw/1", "raw/3", "raw/5"]


def test_old_versions_and_delete_markers_are_seen(bucket: tuple[ObjectStorage, ObjectStorage]) -> None:
    admin, job = bucket
    acme, globex = TenantContext(uuid.uuid4()), TenantContext(uuid.uuid4())
    asyncio.run(put(admin, globex, "raw/a"))
    assert not asyncio.run(lake_erasure.lingers(job, acme))
    asyncio.run(put(admin, acme, "raw/a"))
    asyncio.run(lake_erasure.erase_objects(job, acme, Pieces()))
    assert asyncio.run(lake_erasure.count_objects(job, acme)) == {}
    assert asyncio.run(lake_erasure.lingers(job, acme))  # the version, and the marker over it
    [(key, version, _)] = versions(admin, f"tenant={acme.tenant_id}/")
    admin._client.delete_object(Bucket=admin.bucket, Key=key, VersionId=version)
    assert asyncio.run(lake_erasure.lingers(job, acme))  # the marker alone
    purge(admin, f"tenant={acme.tenant_id}/")
    assert not asyncio.run(lake_erasure.lingers(job, acme))


def test_the_job_may_not_read_an_object_or_remove_a_version(bucket: tuple[ObjectStorage, ObjectStorage]) -> None:
    admin, job = bucket
    acme = TenantContext(uuid.uuid4())
    asyncio.run(put(admin, acme, "raw/a"))
    asyncio.run(admin.put("models/x/w", io.BytesIO(b"x"), tags={}, content_type="text/plain"))
    [(key, version, _)] = versions(admin, f"tenant={acme.tenant_id}/")
    with pytest.raises(ObjectStorageError):
        asyncio.run(job.get(key))
    with pytest.raises(Exception, match="AccessDenied"):
        job._client.delete_object(Bucket=job.bucket, Key=key, VersionId=version)
    with pytest.raises(ObjectStorageError, match="AccessDenied"):
        asyncio.run(job.delete_many(["models/x/w"]))
    assert asyncio.run(admin.exists("models/x/w"))


def test_a_store_that_lists_another_tenant_s_object_deletes_nothing() -> None:
    acme = TenantContext(uuid.uuid4())

    class Wrong:
        deleted = 0

        async def page(self, prefix: str, more: str | None) -> ListingPage:
            theirs = f"tenant={uuid.uuid4()}/raw/a"
            return ListingPage([ListedObject(f"{prefix}raw/a", 1), ListedObject(theirs, 1)], None)

        async def delete_many(self, keys: list[str]) -> None:
            self.deleted += 1

    store = Wrong()
    with pytest.raises(InvalidLakePath):
        asyncio.run(lake_erasure.erase_objects(store, acme, Pieces()))  # type: ignore[arg-type]
    assert store.deleted == 0
