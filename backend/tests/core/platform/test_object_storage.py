import asyncio
import hashlib
import io
import threading
import time
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import IO, Any
from urllib.parse import parse_qs, urlsplit

import pytest
from boto3.exceptions import S3TransferFailedError
from botocore.awsrequest import AWSPreparedRequest, AWSResponse
from botocore.compat import HTTPHeaders
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from s3transfer.exceptions import RetriesExceededError, S3DownloadFailedError

from horizon.core.db_roles import API, INGEST, WORKER
from horizon.core.platform import object_storage
from horizon.core.platform.object_storage import (
    ObjectAccessDenied,
    ObjectNotFound,
    ObjectStorage,
    ObjectStorageError,
)
from horizon.core.settings import Settings, SettingsError, load_settings, require_lake_keys
from horizon.core.workflows.conventions import DEFAULT_TASK_QUEUE
from horizon.entrypoints import api, worker
from horizon_gateway import app as gateway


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


class Body:
    """A response body that breaks off after `cut` bytes when `cut` is set."""

    def __init__(self, data: bytes, cut: int | None = None) -> None:
        self._data, self._cut, self._at = data, cut, 0

    def read(self, size: int) -> bytes:
        if self._cut is not None and self._at >= self._cut:
            raise ReadTimeoutError(endpoint_url="http://127.0.0.1:1")
        piece = self._data[self._at : self._at + size]
        self._at += len(piece)
        return piece

    def close(self) -> None:
        pass


class StubClient:
    """One object of `data`. `error` is raised by every request; `broken` lists the parts (by first byte) whose
    body breaks off, once per entry, and `short` those whose body ends early, once per entry; GETs of parts from
    `replaced_from` on fail as for a newer version; `whole` answers every range with the whole object; `delay`
    gives each part a pause that shrinks with its position, so later parts arrive first."""

    def __init__(
        self,
        data: bytes = b"",
        error: Exception | None = None,
        broken: Sequence[int] = (),
        short: Sequence[int] = (),
        replaced_from: int | None = None,
        whole: bool = False,
        delay: float = 0.0,
    ) -> None:
        self.data, self.error, self.broken, self.short = data, error, list(broken), list(short)
        self.replaced_from, self.whole, self.delay = replaced_from, whole, delay
        self.ranges: list[str] = []
        self.lock = threading.Lock()
        self.running = self.most_running = 0

    def download_fileobj(self, bucket: str, key: str, fileobj: IO[bytes], Config: object) -> None:  # noqa: N803 - boto3's names
        if self.error is not None:
            raise self.error
        fileobj.write(self.data)

    def head_object(self, Bucket: str, Key: str) -> dict[str, object]:  # noqa: N803
        if self.error is not None:
            raise self.error
        return {"ContentLength": len(self.data), "ETag": '"v1"'}

    def get_object(self, Bucket: str, Key: str, Range: str, IfMatch: str) -> dict[str, object]:  # noqa: N803
        assert IfMatch == '"v1"'
        start, end = (int(bound) for bound in Range.removeprefix("bytes=").split("-"))
        if self.replaced_from is not None and start >= self.replaced_from:
            raise client_error("PreconditionFailed")
        with self.lock:
            self.ranges.append(Range)
            self.running += 1
            self.most_running = max(self.most_running, self.running)
        time.sleep(self.delay * (1 - start / max(len(self.data), 1)))
        with self.lock:
            self.running -= 1
        if self.whole:
            return {"Body": Body(self.data), "ContentLength": len(self.data)}
        data = self.data[start : end + 1]
        cut = 1000 if start in self.broken else None
        if cut is not None:
            self.broken.remove(start)
        elif start in self.short:  # one fault per request
            self.short.remove(start)
            data = data[:1000]
        return {"Body": Body(data, cut), "ContentLength": end + 1 - start}


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "GetObject")


def storage_of(client: StubClient) -> ObjectStorage:
    return ObjectStorage(client, "lake")  # type: ignore[arg-type]


MIB = 1024 * 1024
DATA = bytes(range(256)) * (4096 * 70)  # 70 MiB: five parts, more than run at once


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (client_error("NoSuchKey"), ObjectNotFound),
        (client_error("404"), ObjectNotFound),
        (client_error("AccessDenied"), ObjectAccessDenied),
        (client_error("403"), ObjectAccessDenied),
        (client_error("SlowDown"), ObjectStorageError),
        (EndpointConnectionError(endpoint_url="http://127.0.0.1:1"), ObjectStorageError),
        (ReadTimeoutError(endpoint_url="http://127.0.0.1:1"), ObjectStorageError),
        (RetriesExceededError(ReadTimeoutError(endpoint_url="http://127.0.0.1:1")), ObjectStorageError),
        (S3DownloadFailedError("x"), ObjectStorageError),
        (S3TransferFailedError("x"), ObjectStorageError),
    ],
)
def test_only_contract_errors_leave_a_read(error: Exception, raised: type[ObjectStorageError], tmp_path: Path) -> None:
    storage = storage_of(StubClient(error=error))
    for read in (lambda: storage.get("tenant=1/raw/x"), lambda: storage.download("tenant=1/raw/x", tmp_path / "x")):
        with pytest.raises(ObjectStorageError) as caught:
            asyncio.run(read())
        assert type(caught.value) is raised
        assert "lake" in str(caught.value) and "tenant=" not in str(caught.value)  # keys hold tenant ids
        assert caught.value.__cause__ is error  # kept for the logs
    assert not list(tmp_path.iterdir())


def test_a_download_comes_in_parts_in_order_with_the_sha256_of_what_it_wrote(tmp_path: Path) -> None:
    target = tmp_path / "data.bin"
    target.write_bytes(b"old")
    client = StubClient(DATA)
    digest = asyncio.run(storage_of(client).download("k", target))
    assert target.read_bytes() == DATA and digest == hashlib.sha256(DATA).hexdigest()
    assert sorted(client.ranges) == sorted(
        f"bytes={s}-{min(s + 16 * MIB, len(DATA)) - 1}" for s in range(0, len(DATA), 16 * MIB)
    )
    assert [path.name for path in tmp_path.iterdir()] == ["data.bin"]


def test_an_empty_object_is_an_empty_file(tmp_path: Path) -> None:
    digest = asyncio.run(storage_of(StubClient(b"")).download("k", tmp_path / "empty"))
    assert (tmp_path / "empty").read_bytes() == b"" and digest == hashlib.sha256(b"").hexdigest()


def test_a_part_that_breaks_off_is_fetched_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(object_storage, "_PAUSE", 0.0)
    client = StubClient(DATA, broken=[16 * MIB], short=[16 * MIB])  # broken off, then short, then whole
    digest = asyncio.run(storage_of(client).download("k", tmp_path / "data.bin"))
    assert digest == hashlib.sha256(DATA).hexdigest()
    assert client.ranges.count(f"bytes={16 * MIB}-{32 * MIB - 1}") == 3


@pytest.mark.parametrize(
    ("client", "message"),
    [
        (StubClient(DATA, broken=[32 * MIB] * 3), "could not be read"),  # the third part never arrives
        (StubClient(DATA, replaced_from=16 * MIB), "replaced while it was read"),  # after the first part
        (StubClient(DATA, whole=True), "did not send the part asked for"),  # a store that ignores the range
    ],
)
def test_a_failed_download_leaves_no_partial_file_and_the_old_one_unchanged(
    client: StubClient, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(object_storage, "_PAUSE", 0.0)
    target = tmp_path / "data.bin"
    target.write_bytes(b"verified copy")
    with pytest.raises(ObjectStorageError, match=message) as caught:
        asyncio.run(storage_of(client).download("k", target))
    assert type(caught.value) is ObjectStorageError
    assert [path.name for path in tmp_path.iterdir()] == ["data.bin"]
    assert target.read_bytes() == b"verified copy"


def test_an_interrupted_download_leaves_no_partial_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = StubClient(DATA)
    real = client.get_object

    def interrupted(**request: str) -> dict[str, object]:
        if request["Range"].startswith(f"bytes={32 * MIB}-"):
            raise KeyboardInterrupt
        return real(**request)

    monkeypatch.setattr(client, "get_object", interrupted)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(storage_of(client).download("k", tmp_path / "data.bin"))
    assert not list(tmp_path.iterdir())


def test_parts_arriving_out_of_order_are_written_in_order_four_at_most(tmp_path: Path) -> None:
    client = StubClient(DATA, delay=0.2)
    digest = asyncio.run(storage_of(client).download("k", tmp_path / "data.bin"))
    assert digest == hashlib.sha256(DATA).hexdigest()
    assert 1 < client.most_running <= 4


def test_a_cancelled_download_stops_and_leaves_no_file(tmp_path: Path) -> None:
    client = StubClient(DATA, delay=0.5)
    target = tmp_path / "data.bin"

    async def cancel_soon() -> None:
        task = asyncio.ensure_future(storage_of(client).download("k", target))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_soon())  # returns once the thread has stopped
    assert not list(tmp_path.iterdir())
    assert len(client.ranges) <= 4  # no part asked for after the cancellation


def test_presign_part_signs_the_upload_the_number_and_the_size(monkeypatch: pytest.MonkeyPatch) -> None:
    part = signing_storage(monkeypatch).presign_part("k", "m-1", 3, content_length=42, expires=timedelta(minutes=15))

    query = parse_qs(urlsplit(part.url).query)
    assert (query["uploadId"], query["partNumber"], query["X-Amz-Expires"]) == (["m-1"], ["3"], ["900"])
    assert set(query["X-Amz-SignedHeaders"][0].split(";")) == {"content-length", "host"}
    assert part.headers == {"Content-Length": "42"}
    with pytest.raises(ValueError, match="expires"):
        signing_storage(monkeypatch).presign_part("k", "m-1", 3, content_length=42, expires=timedelta(0))


class MultipartClient:
    """A store that refuses to join or abort with `code`."""

    def __init__(self, code: str) -> None:
        self.error = ClientError({"Error": {"Code": code}}, "CompleteMultipartUpload")
        self.asked: dict[str, object] = {}

    def complete_multipart_upload(self, **asked: object) -> None:
        self.asked = asked
        raise self.error

    def abort_multipart_upload(self, **asked: object) -> None:
        raise self.error


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("NoSuchUpload", object_storage.MultipartNotFound),
        ("InvalidPart", object_storage.PartsRefused),
        ("PreconditionFailed", object_storage.ObjectAlreadyExists),
        ("SlowDown", ObjectStorageError),
    ],
)
def test_parts_are_joined_once_and_a_refusal_says_why(code: str, error: type[Exception]) -> None:
    client = MultipartClient(code)
    storage = ObjectStorage(client, "lake")  # type: ignore[arg-type]

    with pytest.raises(error) as refused:
        asyncio.run(storage.complete_multipart("k", "m-1", ['"a"', '"b"']))

    assert type(refused.value) is error
    assert client.asked["IfNoneMatch"] == "*"
    parts = [{"PartNumber": 1, "ETag": '"a"'}, {"PartNumber": 2, "ETag": '"b"'}]
    assert client.asked["MultipartUpload"] == {"Parts": parts}


def test_aborting_an_upload_that_is_not_open_is_no_error() -> None:
    asyncio.run(ObjectStorage(MultipartClient("NoSuchUpload"), "lake").abort_multipart("k", "m-1"))  # type: ignore[arg-type]
    with pytest.raises(ObjectAccessDenied):
        asyncio.run(ObjectStorage(MultipartClient("AccessDenied"), "lake").abort_multipart("k", "m-1"))  # type: ignore[arg-type]


# Each tenant's objects under the tenant's own KMS key (08 §6; issue #396).

TENANT = "0197a000-0000-7000-8000-00000000000a"
KEY_HEADERS = {
    "x-amz-server-side-encryption": "aws:kms",
    "x-amz-server-side-encryption-aws-kms-key-id": f"alias/horizon-dev-tenant-{TENANT}",
    "x-amz-server-side-encryption-bucket-key-enabled": "false",  # KMS is told the object, never only the bucket
}


class Answer:
    """The body of an answer, as urllib3 hands it to botocore."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def stream(self, *_: object, **__: object) -> list[bytes]:
        return [self.body]


class Wire:
    """A real client whose requests stop here: what S3 would be sent, and `refusal` as its answer when one is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, keys: bool = True, refusal: str | None = None) -> None:
        if keys:
            monkeypatch.setenv("HORIZON_KEY_SERVICE", "aws-kms")
            monkeypatch.setenv("HORIZON_TENANT_KEY_PATTERN", "alias/horizon-dev-tenant-{tenant_id}")
        self.sent: list[tuple[str, str, dict[str, str]]] = []
        self.refusal = refusal
        self.storage = ObjectStorage.from_settings(load_settings(local_database_role=API))
        events: Any = self.storage._client.meta.events
        events.register("before-send.s3", self.answer)

    def answer(self, request: AWSPreparedRequest, **_: object) -> AWSResponse:
        headers = {
            name.lower(): value.decode() if isinstance(value, bytes) else str(value)
            for name, value in request.headers.items()
        }
        chosen = {name: value for name, value in headers.items() if name.startswith("x-amz-server-side-encryption")}
        self.sent.append((str(request.method), str(request.url), chosen))
        if self.refusal is not None:
            body = f"<Error><Code>{self.refusal}</Code><Message>arn:aws:kms</Message></Error>".encode()
            return AWSResponse(request.url, 400, HTTPHeaders.from_dict({}), Answer(body))
        body = b"<InitiateMultipartUploadResult><UploadId>m-1</UploadId></InitiateMultipartUploadResult>"
        starts = str(request.url).endswith("?uploads")
        return AWSResponse(request.url, 200, HTTPHeaders.from_dict({"ETag": '"e"'}), Answer(body if starts else b""))

    def put(self, key: str, size: int = 1) -> None:
        asyncio.run(self.storage.put(key, io.BytesIO(b"x" * size), tags={}, content_type="text/csv"))


def test_every_write_under_a_tenants_prefix_names_the_tenants_key(monkeypatch: pytest.MonkeyPatch) -> None:
    key = f"tenant={TENANT}/uploads/u/sales.csv"
    wire = Wire(monkeypatch)

    wire.put(key)
    asyncio.run(wire.storage.create_multipart(key, content_type="text/csv", tags={}))
    link = wire.storage.presign_put(
        key, content_type="text/csv", content_length=1, tags={}, expires=timedelta(minutes=15)
    )

    assert [(method, encryption) for method, _, encryption in wire.sent] == [
        ("PUT", KEY_HEADERS),
        ("POST", KEY_HEADERS),
    ]
    assert KEY_HEADERS.items() <= link.headers.items()  # what the ticket tells its holder to send
    signed = parse_qs(urlsplit(link.url).query)["X-Amz-SignedHeaders"][0].split(";")
    assert set(KEY_HEADERS) <= set(signed)  # and the store refuses the request without them


def test_a_large_object_names_the_key_once_and_its_parts_carry_none(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = Wire(monkeypatch)

    wire.put(f"tenant={TENANT}/uploads/u/big.csv", 16 * 1024 * 1024 + 1)

    start, *others = wire.sent
    assert start[0] == "POST" and start[2] == KEY_HEADERS
    assert [method for method, _, _ in others] == ["PUT", "PUT", "POST"]  # two parts and the join
    assert not any(encryption for _, _, encryption in others)


def test_a_part_url_carries_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    part = Wire(monkeypatch).storage.presign_part(
        f"tenant={TENANT}/uploads/u/sales.csv", "m-1", 1, content_length=42, expires=timedelta(minutes=15)
    )

    assert part.headers == {"Content-Length": "42"}
    assert "encryption" not in part.url


@pytest.mark.parametrize("key", ["models/m/1/weights.bin", f"audit/tenant={TENANT}/2026-12-28.json"])
def test_other_prefixes_name_no_key(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    wire = Wire(monkeypatch)
    wire.put(key)
    assert [encryption for _, _, encryption in wire.sent] == [{}]


@pytest.mark.parametrize("key", ["tenant=x/raw/a", f"tenant={TENANT}", f"tenant={TENANT.upper()}/raw/a"])
def test_a_tenant_prefix_without_an_id_is_not_written(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    wire = Wire(monkeypatch)
    with pytest.raises(ValueError, match="by its id"):
        wire.put(key)
    assert wire.sent == []


def test_without_a_key_per_tenant_nothing_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The local stack has a key pattern, for payloads, and no key at its object store."""
    key = f"tenant={TENANT}/uploads/u/sales.csv"
    wire = Wire(monkeypatch, keys=False)

    wire.put(key)
    link = wire.storage.presign_put(
        key, content_type="text/csv", content_length=1, tags={}, expires=timedelta(minutes=15)
    )

    assert [encryption for _, _, encryption in wire.sent] == [{}]
    assert not KEY_HEADERS.keys() & link.headers.keys()


@pytest.mark.parametrize("code", ["KMS.DisabledException", "KMS.NotFoundException", "KMS.KMSInvalidStateException"])
def test_a_key_that_does_not_work_is_a_storage_error_and_nothing_falls_back(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    key = f"tenant={TENANT}/raw/sales/part-00000.parquet"
    wire = Wire(monkeypatch, refusal=code)

    with pytest.raises(ObjectStorageError, match=code) as refused:
        wire.put(key)
    assert "arn:" not in str(refused.value) and TENANT not in str(refused.value)
    with pytest.raises(ObjectStorageError, match=code):
        asyncio.run(wire.storage.create_multipart(key, content_type="text/csv", tags={}))
    with pytest.raises(ObjectStorageError):
        asyncio.run(wire.storage.get(key))
    writes = [encryption for method, _, encryption in wire.sent if method in {"PUT", "POST"}]
    assert writes and all(encryption == KEY_HEADERS for encryption in writes)


def test_a_runtime_does_not_start_without_the_name_of_the_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    require_lake_keys(load_settings())
    monkeypatch.setenv("HORIZON_KEY_SERVICE", "aws-kms")
    monkeypatch.setenv("HORIZON_TENANT_KEY_PATTERN", "alias/horizon-dev-tenant-{tenant_id}")
    named = load_settings()
    require_lake_keys(named)
    with pytest.raises(SettingsError, match="HORIZON_TENANT_KEY_PATTERN"):
        require_lake_keys(named.model_copy(update={"tenant_key_pattern": None}))


def test_each_runtime_that_writes_objects_makes_that_check() -> None:
    def unnamed(role: str) -> Settings:
        changed = {"key_service": "aws-kms", "tenant_key_pattern": None}
        return load_settings(local_database_role=role).model_copy(update=changed)

    with pytest.raises(SettingsError, match="objects are encrypted under its key"):
        api.create_app(unnamed(API))
    with pytest.raises(SettingsError, match="objects are encrypted under its key"):
        gateway.create_app(unnamed(INGEST))
    with pytest.raises(SettingsError, match="objects are encrypted under its key"):
        worker.refuse_other_credentials(unnamed(WORKER), DEFAULT_TASK_QUEUE)
