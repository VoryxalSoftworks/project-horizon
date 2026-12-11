import asyncio
import io

import pytest

from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings


def test_the_s3_adapter_is_built_from_settings() -> None:
    # One adapter for every substrate: the S3 API is the contract (S3, OCI's S3-compatible endpoint, MinIO).
    storage = ObjectStorage.from_settings(load_settings())

    assert storage.bucket == "horizon-lake-local"
    storage.close()


def test_the_settings_point_the_adapter_at_another_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_S3_ENDPOINT", "https://objectstorage.sa-saopaulo-1.example")
    monkeypatch.setenv("HORIZON_S3_BUCKET", "horizon-sandbox-lake")

    storage = ObjectStorage.from_settings(load_settings())

    assert storage.bucket == "horizon-sandbox-lake"
    assert storage._client.meta.endpoint_url == "https://objectstorage.sa-saopaulo-1.example"
    storage.close()


class RecordingClient:
    def __init__(self) -> None:
        self.extra: dict[str, str] = {}

    def upload_fileobj(self, body: object, bucket: str, key: str, ExtraArgs: dict[str, str], Config: object) -> None:  # noqa: N803 - boto3's names
        self.extra = ExtraArgs


@pytest.mark.parametrize(("object_tags", "sent"), [(True, {"Tagging": "horizon-class=raw"}), (False, {})])
def test_tags_are_sent_only_where_the_store_has_object_tags(object_tags: bool, sent: dict[str, str]) -> None:
    client = RecordingClient()
    storage = ObjectStorage(client, "lake", object_tags=object_tags)  # type: ignore[arg-type]

    asyncio.run(storage.put("k", io.BytesIO(b"x"), tags={"horizon-class": "raw"}, content_type="text/csv"))

    assert client.extra == {"ContentType": "text/csv", **sent}


def test_object_tags_can_be_turned_off_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_S3_OBJECT_TAGS", "false")
    storage = ObjectStorage.from_settings(load_settings())
    assert storage._object_tags is False
    storage.close()
