"""The lake on the local stack's MinIO: each runtime reaches only its prefixes (08-multi-tenancy-and-security
§4.3), anonymous access is refused, objects are encrypted and tagged, and the lifecycle follows
infra/lake/retention.json. Run `make up` first, then `uv run --directory backend pytest -m integration`."""

import asyncio
import io
import json
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import boto3
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import ClientError
from mypy_boto3_s3 import S3Client

from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.lake import CLASS_TAG, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings, local_lake_credentials
from horizon.core.tenancy import TenantContext
from horizon.synthetic import resolve, write_dataset

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]
RETENTION = json.loads((Path(__file__).resolve().parents[3] / "infra/lake/retention.json").read_text(encoding="utf-8"))


def client(role: str) -> S3Client:
    settings = load_settings(local_database_role=role)
    user, secret = local_lake_credentials(role)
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
