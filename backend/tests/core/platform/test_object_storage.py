import asyncio
import io
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from horizon.core.db_roles import API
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


@pytest.mark.parametrize(
    ("endpoint", "tags"),
    [
        (None, True),
        ("http://127.0.0.1:9900", True),
        ("https://ns.compat.objectstorage.sa-saopaulo-1.oraclecloud.com", False),
    ],
)
def test_object_tags_follow_the_store_unless_set(
    monkeypatch: pytest.MonkeyPatch, endpoint: str | None, tags: bool
) -> None:
    if endpoint:
        monkeypatch.setenv("HORIZON_S3_ENDPOINT", endpoint)
    assert load_settings().object_tags is tags
    monkeypatch.setenv("HORIZON_S3_OBJECT_TAGS", str(not tags).lower())
    assert load_settings().object_tags is (not tags)


def test_only_the_runtimes_and_the_administrator_get_lake_credentials() -> None:
    from horizon.core.db_roles import ADMIN, OWNER

    assert load_settings(local_database_role=OWNER).s3_access_key is None  # the migrations never touch the lake
    admin = load_settings(local_database_role=ADMIN).s3_access_key
    assert admin is not None and admin.get_secret_value() == "horizon"
    api = load_settings().s3_access_key
    assert api is not None and api.get_secret_value() == "horizon-api"


def signing_storage(monkeypatch: pytest.MonkeyPatch, *, object_tags: bool = True) -> ObjectStorage:
    """The API's adapter as the settings build it. Signing is local: nothing is sent."""
    monkeypatch.setenv("HORIZON_S3_OBJECT_TAGS", str(object_tags).lower())
    return ObjectStorage.from_settings(load_settings(local_database_role=API))


def test_presign_put_signs_the_key_size_type_tags_and_write_once(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = signing_storage(monkeypatch)

    put = storage.presign_put(
        "tenant=x/uploads/u/sales.csv",
        content_type="text/csv",
        content_length=42,
        tags={"horizon-class": "uploads"},
        expires=timedelta(minutes=15),
    )

    url = urlsplit(put.url)
    query = parse_qs(url.query)
    assert url.path == "/horizon-lake-local/tenant%3Dx/uploads/u/sales.csv"
    assert query["X-Amz-Expires"] == ["900"]
    assert set(query["X-Amz-SignedHeaders"][0].split(";")) == {
        "content-length",
        "content-type",
        "host",
        "if-none-match",
        "x-amz-tagging",
    }
    assert put.headers == {
        "Content-Type": "text/csv",
        "Content-Length": "42",
        "If-None-Match": "*",
        "x-amz-tagging": "horizon-class=uploads",
    }


def test_presign_put_sends_no_tags_where_the_store_has_none(monkeypatch: pytest.MonkeyPatch) -> None:
    put = signing_storage(monkeypatch, object_tags=False).presign_put(
        "k", content_type="text/csv", content_length=1, tags={"horizon-class": "uploads"}, expires=timedelta(minutes=1)
    )

    assert "x-amz-tagging" not in put.headers
    assert "x-amz-tagging" not in put.url


@pytest.mark.parametrize("seconds", [0, 7 * 24 * 3600 + 1])
def test_presign_put_refuses_an_expiry_outside_what_s3_allows(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    with pytest.raises(ValueError, match="expires"):
        signing_storage(monkeypatch).presign_put(
            "k", content_type="text/csv", content_length=1, tags={}, expires=timedelta(seconds=seconds)
        )


def test_presign_get_signs_one_key_for_its_lifetime_as_an_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    get = signing_storage(monkeypatch).presign_get(
        "tenant=x/exports/e/forecast-r.csv", filename="forecast-r.csv", expires=timedelta(seconds=60)
    )

    url = urlsplit(get.url)
    query = parse_qs(url.query)
    assert url.path == "/horizon-lake-local/tenant%3Dx/exports/e/forecast-r.csv"
    assert query["X-Amz-Expires"] == ["60"]
    assert query["response-content-disposition"] == ['attachment; filename="forecast-r.csv"']


@pytest.mark.parametrize("seconds", [0, 7 * 24 * 3600 + 1])
def test_presign_get_refuses_an_expiry_outside_what_s3_allows(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    with pytest.raises(ValueError, match="expires"):
        signing_storage(monkeypatch).presign_get("k", filename="f.csv", expires=timedelta(seconds=seconds))


@pytest.mark.parametrize(
    "filename", ["", 'a".csv', "a/b.csv", "a\\b.csv", "a\r\nb.csv", "a;b.csv", "a\tb.csv", "a\x00b", "ação.csv", ".x"]
)
def test_presign_get_names_only_a_plain_file(monkeypatch: pytest.MonkeyPatch, filename: str) -> None:
    with pytest.raises(ValueError, match="filename"):
        signing_storage(monkeypatch).presign_get("k", filename=filename, expires=timedelta(seconds=60))
