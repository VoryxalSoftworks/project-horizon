"""`/readyz` against the real PostgreSQL, Valkey and MinIO of the local stack. Run `make up` first, then
`uv run --directory backend pytest -m integration`."""

import uuid
from collections.abc import Iterator

import boto3
import pytest
from fastapi.testclient import TestClient
from mypy_boto3_s3 import S3Client

from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database_roles")]  # API role


@pytest.fixture
def s3() -> S3Client:
    settings = load_settings()
    assert settings.s3_access_key and settings.s3_secret_key
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key.get_secret_value(),
        aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
    )


@pytest.fixture
def fresh_bucket(monkeypatch: pytest.MonkeyPatch, s3: S3Client) -> Iterator[str]:
    """A bucket name nobody has created yet; removed after the test if the test created it."""
    bucket = f"horizon-readyz-{uuid.uuid4().hex[:12]}"
    monkeypatch.setenv("HORIZON_S3_BUCKET", bucket)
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
        {"status": "ready", "checks": {"database": "ok", "cache": "ok", "object_storage": "bucket_missing"}},
    )

    s3.create_bucket(Bucket=fresh_bucket)

    assert readyz() == (200, {"status": "ready", "checks": {"database": "ok", "cache": "ok", "object_storage": "ok"}})


def test_rejected_credentials_are_not_ready(monkeypatch: pytest.MonkeyPatch, fresh_bucket: str) -> None:
    monkeypatch.setenv("HORIZON_PG_PASSWORD", "wrong-password")
    monkeypatch.setenv("HORIZON_S3_SECRET_KEY", "wrong-secret")

    status, body = readyz()

    assert status == 503
    assert body["checks"] == {"database": "failed", "cache": "ok", "object_storage": "failed"}
