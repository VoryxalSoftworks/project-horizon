"""Pretrained models' weights in the lake (issue #100), against the local stack's MinIO: the operator publishes a
pinned version once, the worker fetches it into a cache and checks every file, and no runtime writes it."""

import asyncio
import hashlib
import uuid
from collections.abc import Iterator
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

from horizon.core import model_weights
from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.model_weights import Weights, WeightsChanged
from horizon.core.platform.object_storage import ObjectAccessDenied, ObjectNotFound, ObjectStorage
from horizon.core.settings import load_settings, local_lake_credentials
from horizon.entrypoints.admin import main as admin

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


def storage(role: str) -> ObjectStorage:
    return ObjectStorage.from_settings(load_settings(local_database_role=role))


@pytest.fixture
def version(tmp_path: Path) -> Iterator[tuple[Weights, Path]]:
    """A version of a test model with two files, under a fresh name; its objects are removed afterwards."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "config.json").write_text('{"test": true}', encoding="utf-8")
    (source / "model.safetensors").write_bytes(uuid.uuid4().bytes * 1000)
    files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.iterdir()}
    weights = Weights(f"test-{uuid.uuid4().hex[:12]}", "test", uuid.uuid4().hex + "0" * 8, files)
    yield weights, source
    settings = load_settings(local_database_role=ADMIN)
    credentials = local_lake_credentials(ADMIN)
    assert credentials and settings.s3_bucket
    client = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=credentials[0],
        aws_secret_access_key=credentials[1],
    )
    for page in client.get_paginator("list_object_versions").paginate(Bucket=settings.s3_bucket, Prefix=weights.prefix):
        for entry in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
            client.delete_object(Bucket=settings.s3_bucket, Key=entry["Key"], VersionId=entry["VersionId"])


def test_published_weights_are_fetched_once_and_checked(version: tuple[Weights, Path], tmp_path: Path) -> None:
    weights, source = version
    admin_storage, worker = storage(ADMIN), storage(WORKER)
    try:
        written = asyncio.run(model_weights.publish(admin_storage, weights, source))
        assert sorted(written) == [weights.prefix + name for name in sorted(weights.files)]
        assert asyncio.run(model_weights.publish(admin_storage, weights, source)) == []  # once per version

        cache = tmp_path / "cache"
        directory = asyncio.run(model_weights.fetch(worker, weights, cache))
        assert directory == weights.directory(model_weights.private(cache))
        model_weights.verify(weights, directory)
        stamp = (directory / "model.safetensors").stat().st_mtime_ns
        asyncio.run(model_weights.fetch(worker, weights, cache))  # the cache is read, not the lake
        assert (directory / "model.safetensors").stat().st_mtime_ns == stamp

        (directory / "config.json").write_text("{}", encoding="utf-8")  # a changed cached file is fetched again
        asyncio.run(model_weights.fetch(worker, weights, cache))
        model_weights.verify(weights, directory)
    finally:
        admin_storage.close()
        worker.close()


def test_other_bytes_in_the_lake_are_refused_and_not_kept(version: tuple[Weights, Path], tmp_path: Path) -> None:
    weights, source = version
    admin_storage, worker = storage(ADMIN), storage(WORKER)
    try:
        asyncio.run(model_weights.publish(admin_storage, weights, source))
        with (source / "config.json").open("w", encoding="utf-8") as other:
            other.write('{"other": true}')
        with (source / "config.json").open("rb") as body:
            asyncio.run(
                admin_storage.put(
                    weights.prefix + "config.json", body, tags=model_weights.TAGS, content_type="application/json"
                )
            )
        with pytest.raises(WeightsChanged):
            asyncio.run(model_weights.fetch(worker, weights, tmp_path))
        assert not (weights.directory(tmp_path) / "config.json").exists()
        with pytest.raises(WeightsChanged):  # nor is a changed copy published
            asyncio.run(model_weights.publish(admin_storage, weights, source))
    finally:
        admin_storage.close()
        worker.close()


def test_a_version_not_published_is_a_storage_error(version: tuple[Weights, Path], tmp_path: Path) -> None:
    weights, _ = version
    worker = storage(WORKER)
    try:
        # The worker may not list `models/`: S3 answers a missing object as refused, MinIO as missing.
        with pytest.raises((ObjectNotFound, ObjectAccessDenied)):
            asyncio.run(model_weights.fetch(worker, weights, tmp_path))
    finally:
        worker.close()


def test_only_the_operator_writes_weights_and_the_api_cannot_read_them(
    version: tuple[Weights, Path], tmp_path: Path
) -> None:
    weights, source = version
    admin_storage, worker, api = storage(ADMIN), storage(WORKER), storage(API)
    try:
        with pytest.raises(ClientError, match="AccessDenied"):  # `put` passes the store's refusal on
            asyncio.run(model_weights.publish(worker, weights, source))
        asyncio.run(model_weights.publish(admin_storage, weights, source))
        with pytest.raises(ObjectAccessDenied):
            asyncio.run(api.get(weights.prefix + "config.json"))
    finally:
        admin_storage.close()
        worker.close()
        api.close()


def test_the_admin_command_publishes_a_pinned_model(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert admin(["publish-weights", "chronos_bolt_small", "--from", str(tmp_path)]) == 1  # not the pinned files
    assert "chronos_bolt_small: config.json is missing or is not the pinned file" in capsys.readouterr().err
