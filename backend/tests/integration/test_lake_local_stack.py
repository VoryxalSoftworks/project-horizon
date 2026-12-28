"""The lake on the local stack's MinIO: each runtime reaches only its prefixes (08-multi-tenancy-and-security
§4.3), anonymous access is refused, objects are encrypted and tagged, and the lifecycle follows
infra/lake/retention.json. Run `make up` first, then `uv run --directory backend pytest -m integration`."""

import asyncio
import base64
import hashlib
import io
import json
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import boto3
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

from horizon.core.db_roles import ADMIN, API, AUDITOR, INGEST, WORKER
from horizon.core.lake import CLASS_TAG, TenantLake
from horizon.core.platform.object_storage import ObjectAlreadyExists, ObjectStorage
from horizon.core.settings import (
    LOCAL_AUDIT_BUCKET,
    LOCAL_BENCHMARK_LAKE_USER,
    load_settings,
    local_lake_credentials,
    local_lake_user_credentials,
)
from horizon.core.tenancy import TenantContext
from horizon.synthetic import resolve, write_dataset

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]
RETENTION = json.loads((Path(__file__).resolve().parents[3] / "infra/lake/retention.json").read_text(encoding="utf-8"))


def client(role: str, *, lake_user: str | None = None) -> S3Client:
    settings = load_settings(local_database_role=role)
    credentials = local_lake_credentials(role) if lake_user is None else local_lake_user_credentials(lake_user)
    assert credentials is not None
    user, secret = credentials
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=user,
        aws_secret_access_key=secret,
    )


@pytest.fixture
def bucket() -> str:
    name = load_settings().s3_bucket
    assert name
    return name


@pytest.fixture
def tenant(bucket: str) -> Iterator[str]:
    """A fresh tenant prefix, emptied (every version) after the test."""
    root = f"tenant={uuid.uuid4()}/"
    yield root
    admin = client(ADMIN)
    for page in admin.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=root):
        for entry in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
            admin.delete_object(Bucket=bucket, Key=entry["Key"], VersionId=entry["VersionId"])


def allowed(call: Callable[[], object]) -> bool:
    try:
        call()
    except ClientError as exc:
        assert exc.response["Error"]["Code"] == "AccessDenied", exc.response["Error"]["Code"]
        return False
    return True


def test_the_api_writes_uploads_and_reads_exports_only(bucket: str, tenant: str) -> None:
    api, worker = client(API), client(WORKER)
    worker.put_object(Bucket=bucket, Key=f"{tenant}exports/e/report.csv", Body=b"a")

    assert allowed(lambda: api.put_object(Bucket=bucket, Key=f"{tenant}uploads/u/sales.csv", Body=b"a"))
    assert allowed(lambda: api.get_object(Bucket=bucket, Key=f"{tenant}exports/e/report.csv"))
    for data_class in ("raw", "curated", "features", "outputs", "exports"):
        key = f"{tenant}{data_class}/x"
        assert not allowed(lambda key=key: api.put_object(Bucket=bucket, Key=key, Body=b"a")), data_class
    assert not allowed(lambda: api.get_object(Bucket=bucket, Key=f"{tenant}uploads/u/sales.csv"))
    assert not allowed(lambda: api.list_objects_v2(Bucket=bucket, Prefix=tenant))
    assert not allowed(lambda: api.delete_object(Bucket=bucket, Key=f"{tenant}uploads/u/sales.csv"))


def test_the_gateway_identity_writes_only_uploads(bucket: str, tenant: str) -> None:
    gateway, worker = client(INGEST), client(WORKER)
    worker.put_object(Bucket=bucket, Key=f"{tenant}exports/e/report.csv", Body=b"a")

    assert allowed(lambda: gateway.put_object(Bucket=bucket, Key=f"{tenant}uploads/u/source.csv", Body=b"a"))
    for data_class in ("raw", "curated", "features", "outputs", "exports"):
        key = f"{tenant}{data_class}/x"
        assert not allowed(lambda key=key: gateway.put_object(Bucket=bucket, Key=key, Body=b"a")), data_class
    assert not allowed(lambda: gateway.get_object(Bucket=bucket, Key=f"{tenant}uploads/u/source.csv"))
    assert not allowed(lambda: gateway.get_object(Bucket=bucket, Key=f"{tenant}exports/e/report.csv"))
    assert not allowed(lambda: gateway.list_objects_v2(Bucket=bucket, Prefix=tenant))
    assert not allowed(lambda: gateway.delete_object(Bucket=bucket, Key=f"{tenant}uploads/u/source.csv"))


def test_the_worker_stays_inside_tenant_prefixes(bucket: str, tenant: str) -> None:
    worker = client(WORKER)

    for data_class in ("uploads", "raw", "curated", "features", "outputs", "exports"):
        key = f"{tenant}{data_class}/x"
        assert allowed(lambda key=key: worker.put_object(Bucket=bucket, Key=key, Body=b"a")), data_class
    assert allowed(lambda: worker.list_objects_v2(Bucket=bucket, Prefix=tenant))
    assert not allowed(lambda: worker.put_object(Bucket=bucket, Key="outside/x", Body=b"a"))
    assert not allowed(lambda: worker.put_object(Bucket=bucket, Key=f"{tenant}other/x", Body=b"a"))
    assert not allowed(lambda: worker.list_objects_v2(Bucket=bucket))
    assert not allowed(lambda: worker.delete_bucket_lifecycle(Bucket=bucket))
    assert not allowed(lambda: worker.delete_bucket_policy(Bucket=bucket))


def test_the_benchmark_identity_reads_only_public_benchmarks(bucket: str, tenant: str) -> None:
    benchmark, admin = client(ADMIN, lake_user=LOCAL_BENCHMARK_LAKE_USER), client(ADMIN)
    public, private = f"benchmarks/public/test-{uuid.uuid4().hex}/", f"benchmarks/private-{uuid.uuid4().hex}/"
    admin.put_object(Bucket=bucket, Key=f"{public}canonical/items.csv", Body=b"a")
    admin.put_object(Bucket=bucket, Key=f"{private}items.csv", Body=b"a")
    client(WORKER).put_object(Bucket=bucket, Key=f"{tenant}raw/x", Body=b"a")
    try:
        assert allowed(lambda: benchmark.get_object(Bucket=bucket, Key=f"{public}canonical/items.csv"))
        assert allowed(lambda: benchmark.list_objects_v2(Bucket=bucket, Prefix=public))
        assert not allowed(lambda: benchmark.put_object(Bucket=bucket, Key=f"{public}canonical/x.csv", Body=b"a"))
        assert not allowed(lambda: benchmark.delete_object(Bucket=bucket, Key=f"{public}canonical/items.csv"))
        assert not allowed(lambda: benchmark.get_object(Bucket=bucket, Key=f"{tenant}raw/x"))
        assert not allowed(lambda: benchmark.put_object(Bucket=bucket, Key=f"{tenant}uploads/x", Body=b"a"))
        assert not allowed(lambda: benchmark.list_objects_v2(Bucket=bucket, Prefix=tenant))
        assert not allowed(lambda: benchmark.list_objects_v2(Bucket=bucket, Prefix="benchmarks/"))
        assert not allowed(lambda: benchmark.list_objects_v2(Bucket=bucket))
    finally:
        for made in (public, private):  # and nothing else: other tests read their own files beside these
            for page in admin.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=made):
                for entry in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
                    admin.delete_object(Bucket=bucket, Key=entry["Key"], VersionId=entry["VersionId"])


def test_anonymous_requests_are_refused(bucket: str, tenant: str) -> None:
    key = f"{tenant}exports/e/report.csv"
    client(WORKER).put_object(Bucket=bucket, Key=key, Body=b"a")
    endpoint = load_settings().s3_endpoint

    for url in (f"{endpoint}/{bucket}/{key}", f"{endpoint}/{bucket}?list-type=2"):
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(url, timeout=5)  # noqa: S310 - the local stack's endpoint
        assert refused.value.code == 403


def test_the_bucket_is_versioned_encrypted_and_has_the_retention_rules(bucket: str) -> None:
    admin = client(ADMIN)

    assert admin.get_bucket_versioning(Bucket=bucket)["Status"] == "Enabled"
    rule = admin.get_bucket_encryption(Bucket=bucket)["ServerSideEncryptionConfiguration"]["Rules"][0]
    assert rule["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
    rules = {r["ID"]: r for r in admin.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]}
    for data_class, spec in RETENTION["classes"].items():
        assert rules[f"class-{data_class}"]["Filter"]["Tag"] == {"Key": CLASS_TAG, "Value": data_class}
        assert rules[f"class-{data_class}"]["Expiration"]["Days"] == spec["delete_after_days"]
    every = rules["every-object"]
    assert every["NoncurrentVersionExpiration"]["NoncurrentDays"] == RETENTION["noncurrent_version_after_days"]
    assert every["Expiration"] == {"ExpiredObjectDeleteMarker": True}


def test_synthetic_demand_history_round_trips_through_raw(bucket: str, tenant: str, tmp_path: Path) -> None:
    write_dataset(resolve("tiny"), tmp_path)
    demand = pq.read_table(tmp_path / "canonical/demand_history.parquet")
    context = TenantContext(uuid.UUID(tenant.removeprefix("tenant=").rstrip("/")))
    storage = ObjectStorage.from_settings(load_settings(local_database_role=WORKER))
    lake = TenantLake(storage, context)
    prefix = lake.layout.raw("demand_history", date(2026, 12, 11), uuid.uuid4())

    try:
        keys = asyncio.run(lake.write_table(prefix, demand))
        back = asyncio.run(lake.read_table(prefix))
    finally:
        storage.close()

    assert back.equals(demand) and back.schema.metadata == demand.schema.metadata
    admin = client(ADMIN)
    for key in keys:
        assert admin.head_object(Bucket=bucket, Key=key)["ServerSideEncryption"] == "AES256"
        assert admin.get_object_tagging(Bucket=bucket, Key=key)["TagSet"] == [{"Key": CLASS_TAG, "Value": "raw"}]


def test_large_files_go_up_in_parts(bucket: str, tenant: str) -> None:
    context = TenantContext(uuid.UUID(tenant.removeprefix("tenant=").rstrip("/")))
    storage = ObjectStorage.from_settings(load_settings())  # the API: uploads only
    lake = TenantLake(storage, context)
    body = io.BytesIO(bytes(range(256)) * (17 * 4096))  # 17 MiB: above the multipart threshold
    try:
        key = asyncio.run(lake.write_file(lake.layout.uploads(uuid.uuid4()), "sales.csv", body, "text/csv"))
    finally:
        storage.close()

    head = client(ADMIN).head_object(Bucket=bucket, Key=key)
    assert head["ContentLength"] == 17 * 1024 * 1024
    assert "-" in head["ETag"]  # a multipart ETag: <md5 of the parts>-<part count>


def http_put(url: str, body: bytes, headers: Mapping[str, str]) -> int:
    """A PUT with no credentials but the URL's signature, as a browser sends it."""
    request = urllib.request.Request(url, data=body, method="PUT", headers=dict(headers))  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - the local stack's endpoint
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code


def http_get(url: str) -> tuple[int, bytes, str]:
    """A GET with no credentials but the URL's signature: status, body and Content-Disposition."""
    try:
        with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 - the local stack's endpoint
            return int(response.status), response.read(), str(response.headers.get("Content-Disposition"))
    except urllib.error.HTTPError as exc:
        return exc.code, b"", ""


def worker_lake(tenant: str) -> TenantLake:
    context = TenantContext(uuid.UUID(tenant.removeprefix("tenant=").rstrip("/")))
    return TenantLake(ObjectStorage.from_settings(load_settings(local_database_role=WORKER)), context)


def api_lake(tenant: str) -> TenantLake:
    context = TenantContext(uuid.UUID(tenant.removeprefix("tenant=").rstrip("/")))
    return TenantLake(ObjectStorage.from_settings(load_settings(local_database_role=API)), context)


def test_presigned_upload_lands_in_the_tenant_uploads_prefix(bucket: str, tenant: str) -> None:
    body = b"item_code,period_start,quantity\nA,2026-01-05,3\n"
    upload_id = uuid.uuid4()

    key, put = api_lake(tenant).presign_upload(
        upload_id, "sales.csv", content_type="text/csv", size=len(body), expires=timedelta(minutes=5)
    )

    assert http_put(put.url, body, put.headers) == 200
    assert key == f"{tenant}uploads/{upload_id}/sales.csv"
    admin = client(ADMIN)
    assert admin.get_object(Bucket=bucket, Key=key)["Body"].read() == body
    assert admin.get_object_tagging(Bucket=bucket, Key=key)["TagSet"] == [{"Key": CLASS_TAG, "Value": "uploads"}]


def test_presigned_url_is_scoped_to_one_key_one_size_and_one_write(bucket: str, tenant: str) -> None:
    body = b"a,b\n1,2\n"
    lake = api_lake(tenant)
    _, put = lake.presign_upload(
        uuid.uuid4(), "a.csv", content_type="text/csv", size=len(body), expires=timedelta(minutes=5)
    )
    other_key = put.url.replace("/a.csv?", "/b.csv?")

    assert http_put(other_key, body, put.headers) == 403
    assert http_put(put.url, body + b"3,4\n", {**put.headers, "Content-Length": str(len(body) + 4)}) == 403
    assert http_put(put.url, body, {**put.headers, "Content-Type": "text/plain"}) == 403
    assert http_put(put.url, body, put.headers) == 200
    assert http_put(put.url, b"x,y\n9,9\n", put.headers) == 412  # written once, never replaced


def test_presigned_url_expires(tenant: str) -> None:
    body = b"a\n1\n"
    _, put = api_lake(tenant).presign_upload(
        uuid.uuid4(), "a.csv", content_type="text/csv", size=len(body), expires=timedelta(seconds=1)
    )
    time.sleep(2)

    assert http_put(put.url, body, put.headers) == 403


def test_a_presigned_download_reads_one_export_until_it_expires(tenant: str) -> None:
    export_id, body = uuid.uuid4(), b"item_code,forecast\nA,3\n"
    asyncio.run(
        worker_lake(tenant).write_file(
            worker_lake(tenant).layout.exports(export_id), "f.csv", io.BytesIO(body), "text/csv"
        )
    )
    lake = api_lake(tenant)

    link = lake.presign_download(export_id, "f.csv", expires=timedelta(seconds=2))
    status, read, disposition = http_get(link.url)
    other = http_get(link.url.replace("/f.csv?", "/g.csv?"))[0]
    time.sleep(3)

    assert (status, read, disposition) == (200, body, 'attachment; filename="f.csv"')
    assert other == 403
    assert http_get(link.url)[0] == 403


# The audit bucket (08 §10; issue #213): each sealed day's digest is written once, locked in compliance mode.


def _audit_storage() -> ObjectStorage:
    return ObjectStorage.from_settings(load_settings(local_database_role=AUDITOR))


def test_the_audit_bucket_is_locked_in_compliance_mode() -> None:
    lock = client(ADMIN).get_object_lock_configuration(Bucket=LOCAL_AUDIT_BUCKET)["ObjectLockConfiguration"]
    assert lock["ObjectLockEnabled"] == "Enabled"
    assert lock["Rule"]["DefaultRetention"]["Mode"] == "COMPLIANCE"


def test_a_digest_cannot_be_deleted_or_overwritten() -> None:
    storage = _audit_storage()
    key = f"audit/tenant={uuid.uuid4()}/date=2026-12-18/digest.json"
    until = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=2)
    asyncio.run(storage.put_locked(key, b'{"digest": "a"}', content_type="application/json", retain_until=until))

    with pytest.raises(ObjectAlreadyExists):
        asyncio.run(storage.put_locked(key, b'{"digest": "b"}', content_type="application/json", retain_until=until))
    (first,) = asyncio.run(storage.versions(key))
    retention = asyncio.run(storage.retention(key, first.version_id))
    assert retention is not None
    assert retention.mode == "COMPLIANCE"
    assert retention.until >= until

    admin = client(ADMIN)  # the store's root user: compliance mode binds it too
    with pytest.raises(ClientError, match="AccessDenied|locked|WORM"):
        admin.delete_object(Bucket=LOCAL_AUDIT_BUCKET, Key=key, VersionId=first.version_id)
    with pytest.raises(ClientError):
        admin.put_object_retention(
            Bucket=LOCAL_AUDIT_BUCKET,
            Key=key,
            VersionId=first.version_id,
            Retention={"Mode": "GOVERNANCE", "RetainUntilDate": datetime.now(UTC) + timedelta(seconds=5)},
        )
    # A locked put without the write-once condition adds a version, which the check reports; the locked first
    # version stays as it was.
    _locked_put(client(AUDITOR), key, b'{"digest": "c"}')
    versions = asyncio.run(storage.versions(key))
    assert len(versions) == 2
    assert versions[0] == first
    assert asyncio.run(storage.get_version(key, first.version_id)) == b'{"digest": "a"}'


def _locked_put(s3: S3Client, key: str, body: bytes) -> None:
    s3.put_object(
        Bucket=LOCAL_AUDIT_BUCKET,
        Key=key,
        Body=body,
        ContentMD5=base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode(),
        ObjectLockMode="COMPLIANCE",
        ObjectLockRetainUntilDate=datetime.now(UTC) + timedelta(minutes=2),
    )


def test_the_audit_worker_writes_only_locked_digests() -> None:
    key = f"audit/tenant={uuid.uuid4()}/date=2026-12-18/digest.json"
    with pytest.raises(ClientError, match="AccessDenied"):
        client(AUDITOR).put_object(Bucket=LOCAL_AUDIT_BUCKET, Key=key, Body=b"{}")


def test_a_locked_put_fails_on_a_bucket_without_object_lock(bucket: str, tenant: str) -> None:
    lake = ObjectStorage.from_settings(load_settings(local_database_role=ADMIN))
    until = datetime.now(UTC) + timedelta(minutes=2)
    with pytest.raises(ClientError):
        asyncio.run(
            lake.put_locked(f"{tenant}raw/digest.json", b"{}", content_type="application/json", retain_until=until)
        )


def test_the_audit_worker_deletes_nothing_and_reaches_only_its_bucket(bucket: str, tenant: str) -> None:
    audit = client(AUDITOR)
    key = f"audit/tenant={uuid.uuid4()}/date=2026-12-18/digest.json"
    _locked_put(audit, key, b"{}")
    with pytest.raises(ClientError, match="AccessDenied"):
        audit.delete_object(Bucket=LOCAL_AUDIT_BUCKET, Key=key)
    with pytest.raises(ClientError, match="AccessDenied"):
        audit.put_object(Bucket=LOCAL_AUDIT_BUCKET, Key="elsewhere/x", Body=b"{}")
    with pytest.raises(ClientError, match="AccessDenied"):
        audit.put_object(Bucket=bucket, Key=f"{tenant}raw/x", Body=b"{}")
    for role in (API, WORKER):
        with pytest.raises(ClientError, match="AccessDenied"):
            client(role).get_object(Bucket=LOCAL_AUDIT_BUCKET, Key=key)
        with pytest.raises(ClientError, match="AccessDenied"):
            client(role).put_object(Bucket=LOCAL_AUDIT_BUCKET, Key=key, Body=b"{}")
