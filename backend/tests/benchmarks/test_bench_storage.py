"""A benchmark dataset in the local stack's bucket, read through the platform contract (ADR-0017)."""

import asyncio
import io
import uuid
from dataclasses import replace
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

from horizon.benchmarks.datasets import DEMAND_FILE, ITEMS_FILE, DatasetMismatch, open_lake
from horizon.benchmarks.manifest import load_manifest
from horizon.benchmarks.runner import run
from horizon.core.db_roles import ADMIN, WORKER
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings, local_lake_credentials

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

MANIFEST = Path(__file__).resolve().parents[3] / "benchmarks" / "datasets.toml"


def test_dataset_round_trips_through_minio(tmp_path: Path) -> None:
    manifest = load_manifest(MANIFEST)
    generated, _ = run(manifest, "synthetic-tiny", tmp_path / "generated")
    directory = tmp_path / "generated" / "datasets" / "synthetic-tiny"
    prefix = f"benchmarks/public/test-{uuid.uuid4().hex}/"
    storage = ObjectStorage.from_settings(load_settings(local_database_role=ADMIN))
    try:
        for name in (DEMAND_FILE, ITEMS_FILE):
            body = io.BytesIO((directory / name).read_bytes())
            asyncio.run(storage.put(prefix + name, body, tags={}, content_type="text/csv"))
    finally:
        storage.close()
    public = replace(
        manifest.get("synthetic-tiny"),
        name="stored",
        source="object-storage",
        profile=None,
        seed=None,
        uri=f"s3://{storage.bucket}/{prefix}",
        license="CC BY 4.0",
    )

    stored, _ = run(replace(manifest, datasets={"stored": public}), "stored", tmp_path / "read", open_storage=open_lake)

    assert {name: model.metrics for name, model in stored.models.items()} == {
        name: model.metrics for name, model in generated.models.items()
    }
    pinned_elsewhere = replace(public, name="pinned", sha256="0" * 64)
    with pytest.raises(DatasetMismatch, match="sha256"):
        run(replace(manifest, datasets={"pinned": pinned_elsewhere}), "pinned", tmp_path / "read")


def test_the_harness_reads_as_the_benchmark_identity() -> None:
    """Not as the administrator: the harness reaches no tenant prefix."""
    key = f"tenant={uuid.uuid4()}/raw/x"
    worker = ObjectStorage.from_settings(load_settings(local_database_role=WORKER))
    storage = open_lake()
    try:
        asyncio.run(worker.put(key, io.BytesIO(b"a"), tags={}, content_type="text/csv"))
        with pytest.raises(ClientError) as refused:
            asyncio.run(storage.get(key))
        assert refused.value.response["Error"]["Code"] == "AccessDenied"
    finally:
        worker.close()
        storage.close()
        _remove_every_version(key)


def _remove_every_version(key: str) -> None:
    settings = load_settings(local_database_role=ADMIN)
    user, secret = local_lake_credentials(ADMIN) or ("", "")
    admin = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=user,
        aws_secret_access_key=secret,
    )
    for version in admin.list_object_versions(Bucket=settings.s3_bucket or "", Prefix=key).get("Versions", []):
        admin.delete_object(Bucket=settings.s3_bucket or "", Key=key, VersionId=version["VersionId"])
