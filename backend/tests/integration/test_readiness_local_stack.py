"""`/readyz` against the real PostgreSQL, Valkey, MinIO, Keycloak and Temporal of the local stack. Run `make up`
first, then `uv run --directory backend pytest -m integration`."""

import uuid
from collections.abc import Iterator

import boto3
import pytest
from fastapi.testclient import TestClient
from mypy_boto3_s3 import S3Client

from horizon.core.db_roles import ADMIN
from horizon.core.settings import load_settings, local_lake_credentials
from horizon.entrypoints.api import create_app

# The API role and the realm whose keys `identity` fetches. CI starts with neither.
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database_roles", "local_keycloak")]


@pytest.fixture
def s3() -> S3Client:
    settings = load_settings()
    user, secret = local_lake_credentials(ADMIN)
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=user,
        aws_secret_access_key=secret,
    )


@pytest.fixture
def fresh_bucket(monkeypatch: pytest.MonkeyPatch, s3: S3Client) -> Iterator[str]:
    """A bucket name nobody has created yet, probed as root (a runtime's policy names only the lake bucket);
    removed after the test if the test created it."""
    bucket = f"horizon-readyz-{uuid.uuid4().hex[:12]}"
    user, secret = local_lake_credentials(ADMIN)
    monkeypatch.setenv("HORIZON_S3_BUCKET", bucket)
    monkeypatch.setenv("HORIZON_S3_ACCESS_KEY", user)
    monkeypatch.setenv("HORIZON_S3_SECRET_KEY", secret)
    yield bucket
    if bucket in {b["Name"] for b in s3.list_buckets().get("Buckets", [])}:
        s3.delete_bucket(Bucket=bucket)


def readyz() -> tuple[int, dict[str, object]]:
    with TestClient(create_app(load_settings())) as client:
        response = client.get("/readyz")
    return response.status_code, response.json()


def test_readyz_against_local_stack(fresh_bucket: str, s3: S3Client) -> None:
    assert readyz() == (
        200,
        {
            "status": "ready",
            "checks": {
                "database": "ok",
                "cache": "ok",
                "object_storage": "bucket_missing",
                "identity": "ok",
                "workflows": "ok",
            },
        },
    )

    s3.create_bucket(Bucket=fresh_bucket)

    assert readyz() == (
        200,
        {
            "status": "ready",
            "checks": {"database": "ok", "cache": "ok", "object_storage": "ok", "identity": "ok", "workflows": "ok"},
        },
    )


@pytest.mark.usefixtures("local_lake")
def test_the_api_is_ready_with_its_own_scoped_lake_user() -> None:
    # The API's lake user may not list the bucket; the probe needs only GetBucketLocation.
    assert readyz() == (
        200,
        {
            "status": "ready",
            "checks": {"database": "ok", "cache": "ok", "object_storage": "ok", "identity": "ok", "workflows": "ok"},
        },
    )


def test_rejected_credentials_are_not_ready(monkeypatch: pytest.MonkeyPatch, fresh_bucket: str) -> None:
    monkeypatch.setenv("HORIZON_PG_PASSWORD", "wrong-password")
    monkeypatch.setenv("HORIZON_S3_SECRET_KEY", "wrong-secret")

    status, body = readyz()

    assert status == 503
    assert body["checks"] == {
        "database": "failed",
        "cache": "ok",
        "object_storage": "failed",
        "identity": "ok",
        "workflows": "ok",
    }
