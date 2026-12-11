import pytest

from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings


def test_the_s3_adapter_is_built_from_settings() -> None:
    # One adapter for every substrate: the S3 API is the contract (S3, OCI's S3-compatible endpoint, MinIO).
    storage = ObjectStorage.from_settings(load_settings())

    assert storage.bucket == "horizon-lake"
    storage.close()


def test_the_settings_point_the_adapter_at_another_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_S3_ENDPOINT", "https://objectstorage.sa-saopaulo-1.example")
    monkeypatch.setenv("HORIZON_S3_BUCKET", "horizon-sandbox-lake")

    storage = ObjectStorage.from_settings(load_settings())

    assert storage.bucket == "horizon-sandbox-lake"
    assert storage._client.meta.endpoint_url == "https://objectstorage.sa-saopaulo-1.example"
    storage.close()
