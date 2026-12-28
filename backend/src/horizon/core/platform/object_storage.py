"""Object storage over the S3 API, the only place boto3 is imported (ADR-0017)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import logging
import os
import re
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import IO, TYPE_CHECKING
from urllib.parse import urlencode

import boto3
from boto3.exceptions import Boto3Error
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from s3transfer.exceptions import RetriesExceededError, S3DownloadFailedError, S3ValidationError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from horizon.core.settings import Settings

logger = logging.getLogger("horizon.object_storage")

_MISSING_BUCKET_CODES = frozenset({"404", "NoSuchBucket", "NotFound"})
_MISSING_OBJECT_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
_DENIED_CODES = frozenset({"403", "AccessDenied"})  # a HEAD has no body, so only its status
_PARTS_CODES = frozenset({"InvalidPart", "InvalidPartOrder", "EntityTooSmall"})
_CHANGED_CODES = frozenset({"412", "PreconditionFailed"})  # If-Match no longer matches
_PART_ATTEMPTS = 3  # a part whose body breaks off is fetched again; botocore already retries the requests
_PAUSE = 0.5  # seconds before a part is fetched again, growing with each attempt
_READ = 1024 * 1024  # a part's body is read 1 MiB at a time into the part's buffer

# Objects above 16 MiB go up in 16 MiB parts, four at a time: memory per transfer stays near 64 MiB, and a
# failed part is retried alone.
_PART, _PARALLEL = 16 * 1024 * 1024, 4
_TRANSFER = TransferConfig(multipart_threshold=_PART, multipart_chunksize=_PART, max_concurrency=_PARALLEL)


class BucketState(StrEnum):
    PRESENT = "present"
    MISSING = "missing"


# SigV4 query signatures last at most seven days; S3 refuses a longer expiry.
_MAX_PRESIGN = timedelta(days=7)

_TENANT_KEY = re.compile(r"tenant=([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/")
# The requests that choose an object's encryption. The parts of an upload and its join take what its start chose.
_ENCRYPTING = ("PutObject", "CreateMultipartUpload", "CopyObject")

_DOWNLOAD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")  # nothing to escape in Content-Disposition


@dataclass(frozen=True, slots=True)
class PresignedPut:
    """A URL that lets its holder PUT one object, once, without credentials of their own.

    The request must carry exactly `headers`: the store refuses another size, content type or tag, and a second
    PUT to the same key (`If-None-Match: *`), so the object, once written, stays as it was sent.
    """

    url: str
    headers: Mapping[str, str]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PresignedPart:
    """A URL that lets its holder PUT one part of a multipart upload, of exactly the size in `headers`."""

    url: str
    headers: Mapping[str, str]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PresignedGet:
    """A URL that lets its holder GET one object until `expires_at`, without credentials of their own."""

    url: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ObjectVersion:
    version_id: str
    last_modified: datetime


@dataclass(frozen=True, slots=True)
class ListedObject:
    key: str
    size: int


@dataclass(frozen=True, slots=True)
class ListingPage:
    objects: list[ListedObject]
    more: str | None  # what asks for the next page; None at the end. A page may be empty and not the last


@dataclass(frozen=True, slots=True)
class Retention:
    """An object version's Object Lock: `COMPLIANCE` cannot be shortened or removed by anyone until `until`."""

    mode: str
    until: datetime


class ObjectAlreadyExists(Exception):
    """A write-once put found an object at the key already."""


class ObjectStorageError(Exception):
    """The store could not serve the object: unreachable, timed out, refused, or the object changed while it was
    read. No boto3 or botocore type is raised by `get` or `download`, only this class and its subclasses.

    Messages name the bucket only. The store's own error is chained for debugging; it may name the key, which
    holds the tenant id, as other logs of the tenant's work do."""


class ObjectNotFound(ObjectStorageError):
    """No object at the key."""


class MultipartNotFound(ObjectStorageError):
    """The store has no such unfinished upload: it was joined, aborted, or removed for its age."""


class PartsRefused(ObjectStorageError):
    """The parts named are not the ones the store holds, or one but the last is under the store's minimum."""


class ObjectAccessDenied(ObjectStorageError):
    """This identity may not read the object. A missing key looks the same to an identity that may not list
    the prefix: S3 hides whether the key exists."""


@contextlib.contextmanager
def _contract_errors(bucket: str) -> Iterator[None]:
    """The store's errors as contract errors."""
    try:
        yield
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code"))
        if code in _MISSING_OBJECT_CODES:
            raise ObjectNotFound(f"no such object in bucket {bucket}") from exc
        if code in _DENIED_CODES:
            raise ObjectAccessDenied(f"access denied to an object in bucket {bucket}") from exc
        if code in _CHANGED_CODES:
            raise ObjectStorageError(f"an object in bucket {bucket} was replaced while it was read") from exc
        raise ObjectStorageError(f"the store refused a request in bucket {bucket} ({code})") from exc
    # boto3's transfers raise their own types when a body breaks off and their retries run out.
    except (BotoCoreError, Boto3Error, RetriesExceededError, S3DownloadFailedError, S3ValidationError) as exc:
        raise ObjectStorageError(
            f"the store could not be read or written for bucket {bucket} ({type(exc).__name__})"
        ) from exc


def _multipart_error(error: ObjectStorageError, bucket: str) -> Exception:
    """What a refused request on a multipart upload means, from the store's code."""
    cause = error.__cause__
    code = str(cause.response.get("Error", {}).get("Code")) if isinstance(cause, ClientError) else ""
    if code == "NoSuchUpload":
        return MultipartNotFound(f"no such unfinished upload in bucket {bucket}")
    if code in _PARTS_CODES:
        return PartsRefused(f"the parts are not the ones the store holds in bucket {bucket} ({code})")
    if code in _CHANGED_CODES:
        return ObjectAlreadyExists(f"an object is already at the key in bucket {bucket}")
    return error


class ObjectStorage:
    """The configured bucket on an S3-API object store (MinIO locally, S3 or OCI Object Storage deployed)."""

    def __init__(
        self,
        client: S3Client,
        bucket: str,
        *,
        object_tags: bool = True,
        object_retention: bool = True,
        tenant_key_pattern: str | None = None,
    ) -> None:
        self._client = client
        self.bucket = bucket
        # Where each tenant has a KMS key, the name of it: every object under `tenant={id}/` is encrypted under it.
        self._tenant_key_pattern = tenant_key_pattern
        if tenant_key_pattern is not None:
            # On the client, below boto3's transfers, which refuse `BucketKeyEnabled`: no write can leave the key out.
            for operation in _ENCRYPTING:
                client.meta.events.register(f"provide-client-params.s3.{operation}", self._under_the_tenants_key)
        self._object_tags = object_tags  # off where the store's S3 API has no object tags (OCI)
        # Each download holds up to four parts of 16 MiB and four connections: as many downloads at once as the
        # client's connection pool serves, so a process holds at most that many times 64 MiB of parts.
        pool = getattr(getattr(client, "meta", None), "config", None)
        connections = getattr(pool, "max_pool_connections", None) or 10  # botocore's default
        self._downloads = threading.BoundedSemaphore(max(1, connections // _PARALLEL))
        self._object_retention = object_retention  # off where it has no per-object Object Lock (OCI)

    @classmethod
    def from_settings(cls, settings: Settings) -> ObjectStorage:
        """For data: retries with backoff, and timeouts long enough for a 16 MiB part."""
        config = Config(
            connect_timeout=5,
            read_timeout=60,
            retries={"mode": "standard", "max_attempts": 5},
            # One client per process, shared by every concurrent task; each transfer opens up to four connections.
            max_pool_connections=settings.s3_max_connections,
            # Checksums only where the API requires them: other stores that speak the S3 API (OCI, older MinIO)
            # reject the trailing checksums boto3 sends by default. TLS and the store's MD5 checks still apply.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            # Pre-signed URLs must be SigV4: botocore's default for them can be SigV2, which signs no headers, so
            # the size, type and write-once conditions of `presign_put` would not hold.
            signature_version="s3v4",
        )
        return cls(
            _client(settings, config),
            _bucket(settings),
            object_tags=settings.object_tags,
            object_retention=settings.object_retention,
            tenant_key_pattern=settings.lake_key_pattern,
        )

    @classmethod
    def for_probe(cls, settings: Settings) -> ObjectStorage:
        """For the readiness probe: one attempt within the probe's timeout."""
        timeout = settings.readiness_timeout_seconds
        config = Config(connect_timeout=timeout, read_timeout=timeout, retries={"max_attempts": 1})
        return cls(_client(settings, config), _bucket(settings))

    def _under_the_tenants_key(self, params: dict[str, object], **_: object) -> None:
        """Add to a write's parameters the encryption of the tenant whose prefix the key is in."""
        params.update(self._encryption(str(params["Key"])))

    def _encryption(self, key: str) -> dict[str, object]:
        """How the object at `key` is encrypted: under its tenant's KMS key, or as the bucket does by default (nothing
        here) for an object of no tenant and where tenants have no key of their own.

        No S3 Bucket Key: with one, KMS is told the bucket and not the object, and the policy of a tenant's key could
        not hold it to the tenant's prefix (08 §6)."""
        if self._tenant_key_pattern is None or not key.startswith("tenant="):
            return {}
        tenant = _TENANT_KEY.match(key)
        if tenant is None:
            raise ValueError("a key under tenant= names the tenant by its id")
        return {
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": self._tenant_key_pattern.replace("{tenant_id}", tenant.group(1)),
            "BucketKeyEnabled": False,
        }

    async def bucket_state(self) -> BucketState:
        """`PRESENT` or `MISSING`. Raises when the store is unreachable or rejects the credentials.

        GetBucketLocation, not HeadBucket: HeadBucket needs `s3:ListBucket` on the whole bucket, which a
        runtime scoped to its own prefixes does not have.
        """
        try:
            await asyncio.to_thread(self._client.get_bucket_location, Bucket=self.bucket)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) in _MISSING_BUCKET_CODES:
                return BucketState.MISSING
            raise
        return BucketState.PRESENT

    async def put(self, key: str, body: IO[bytes], *, tags: Mapping[str, str], content_type: str) -> None:
        """Upload `body` (multipart above 16 MiB) with object tags, which lifecycle rules filter on.

        Where object tags are off, the tags are not sent: the lifecycle there matches key patterns instead. Raises
        `ObjectStorageError` when the store refuses it: a tenant's KMS key that is missing or disabled, for one.
        """
        extra = {"ContentType": content_type}
        if self._object_tags:
            extra["Tagging"] = urlencode(tags)
        with _contract_errors(self.bucket):
            await asyncio.to_thread(
                self._client.upload_fileobj, body, self.bucket, key, ExtraArgs=extra, Config=_TRANSFER
            )

    async def put_locked(self, key: str, body: bytes, *, content_type: str, retain_until: datetime) -> None:
        """Write `body` once, locked in compliance mode until `retain_until`: nobody, not even the bucket's owner,
        can delete or shorten it before then. Raises `ObjectAlreadyExists` when the key holds an object already.

        The bucket must have Object Lock enabled. Where the store has no per-object retention (OCI), the bucket's
        locked retention rule does the same, and only the write-once condition is sent.
        """
        params: dict[str, object] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": body,
            "ContentType": content_type,
            "IfNoneMatch": "*",
            # A put with Object Lock headers must carry its checksum; MD5 is the one every S3 API takes.
            "ContentMD5": base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode(),
        }
        if self._object_retention:
            params |= {"ObjectLockMode": "COMPLIANCE", "ObjectLockRetainUntilDate": retain_until}
        try:
            await asyncio.to_thread(self._client.put_object, **params)  # type: ignore[arg-type]
        except ClientError as exc:
            # 412: the key holds an object; 409: another write-once put of the key is in flight (S3).
            if str(exc.response.get("Error", {}).get("Code")) in {
                "PreconditionFailed",
                "412",
                "ConditionalRequestConflict",
                "409",
            }:
                raise ObjectAlreadyExists(f"an object is already at the key in bucket {self.bucket}") from None
            raise

    async def versions(self, key: str) -> list[ObjectVersion]:
        """Every version of the object at `key`, the oldest first; delete markers are not versions."""
        found: list[ObjectVersion] = []
        paginator = self._client.get_paginator("list_object_versions")
        pages = await asyncio.to_thread(lambda: list(paginator.paginate(Bucket=self.bucket, Prefix=key)))
        for page in pages:
            for item in page.get("Versions", []):
                if item["Key"] == key:
                    found.append(ObjectVersion(item["VersionId"], item["LastModified"]))
        return sorted(found, key=lambda version: version.last_modified)

    async def get_version(self, key: str, version_id: str) -> bytes:
        """One version's bytes. Raises `ObjectNotFound` when there is no such version."""
        try:
            response = await asyncio.to_thread(
                self._client.get_object, Bucket=self.bucket, Key=key, VersionId=version_id
            )
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) in _MISSING_OBJECT_CODES | {"NoSuchVersion"}:
                raise ObjectNotFound(f"no such object in bucket {self.bucket}") from None
            raise
        return await asyncio.to_thread(response["Body"].read)

    async def retention(self, key: str, version_id: str) -> Retention | None:
        """The version's Object Lock retention, or None when it has none."""
        try:
            response = await asyncio.to_thread(
                self._client.get_object_retention, Bucket=self.bucket, Key=key, VersionId=version_id
            )
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) == "NoSuchObjectLockConfiguration":
                return None
            raise
        lock = response.get("Retention", {})
        if "Mode" not in lock or "RetainUntilDate" not in lock:
            return None
        return Retention(lock["Mode"], lock["RetainUntilDate"])

    def presign_put(
        self, key: str, *, content_type: str, content_length: int, tags: Mapping[str, str], expires: timedelta
    ) -> PresignedPut:
        """A write-once URL for one object of exactly `content_length` bytes, signed with this runtime's
        credentials: the holder can do nothing those credentials can't, and nothing but this one PUT.

        Signing is local (no request). Where object tags are off, no tag is signed or sent. The write-once
        condition needs the store to honour `If-None-Match` on PUT: S3 and MinIO do (tested); OCI's S3 API is
        to be checked with the sandbox (#91). Callers that need the file unchanged also record its checksum.
        """
        if not timedelta(seconds=1) <= expires <= _MAX_PRESIGN:
            raise ValueError("expires must be between one second and seven days")
        params: dict[str, object] = {
            "Bucket": self.bucket,
            "Key": key,
            "ContentType": content_type,
            "ContentLength": content_length,
            "IfNoneMatch": "*",
        }
        headers = {"Content-Type": content_type, "Content-Length": str(content_length), "If-None-Match": "*"}
        if self._object_tags:
            params["Tagging"] = headers["x-amz-tagging"] = urlencode(tags)
        if encryption := self._encryption(key):  # the client signs these; the holder of the URL must send them
            headers |= {
                "x-amz-server-side-encryption": str(encryption["ServerSideEncryption"]),
                "x-amz-server-side-encryption-aws-kms-key-id": str(encryption["SSEKMSKeyId"]),
                "x-amz-server-side-encryption-bucket-key-enabled": "false",
            }
        url = self._client.generate_presigned_url("put_object", Params=params, ExpiresIn=int(expires.total_seconds()))
        return PresignedPut(url=url, headers=headers, expires_at=datetime.now(UTC) + expires)

    async def create_multipart(self, key: str, *, content_type: str, tags: Mapping[str, str]) -> str:
        """Start an object that arrives in parts and return the store's id for it. Nothing is at `key` until
        `complete_multipart`; an upload that is never joined goes with the bucket's lifecycle. The tenant's KMS key is
        named here, and the store uses it for every part."""
        extra = {"Tagging": urlencode(tags)} if self._object_tags else {}
        with _contract_errors(self.bucket):
            started = await asyncio.to_thread(
                self._client.create_multipart_upload,
                Bucket=self.bucket,
                Key=key,
                ContentType=content_type,
                **extra,  # type: ignore[arg-type]
            )
        return started["UploadId"]

    def presign_part(
        self, key: str, multipart_id: str, number: int, *, content_length: int, expires: timedelta
    ) -> PresignedPart:
        """A URL for part `number` (from 1) of exactly `content_length` bytes. Signing is local (no request). Sending a
        part again replaces it, so a part whose answer was lost is sent again safely."""
        if not timedelta(seconds=1) <= expires <= _MAX_PRESIGN:
            raise ValueError("expires must be between one second and seven days")
        params = {
            "Bucket": self.bucket,
            "Key": key,
            "UploadId": multipart_id,
            "PartNumber": number,
            "ContentLength": content_length,
        }
        url = self._client.generate_presigned_url("upload_part", Params=params, ExpiresIn=int(expires.total_seconds()))
        return PresignedPart(url, {"Content-Length": str(content_length)}, datetime.now(UTC) + expires)

    async def complete_multipart(self, key: str, multipart_id: str, etags: Sequence[str]) -> None:
        """Join the parts, whose ETags are given in order, into the object at `key`, once: raises
        `ObjectAlreadyExists` when the key holds an object, `MultipartNotFound` when the upload is not open any more
        (it may be joined already) and `PartsRefused` when the store holds other parts."""
        parts = [{"PartNumber": number, "ETag": etag} for number, etag in enumerate(etags, start=1)]
        try:
            with _contract_errors(self.bucket):
                await asyncio.to_thread(
                    self._client.complete_multipart_upload,
                    Bucket=self.bucket,
                    Key=key,
                    UploadId=multipart_id,
                    MultipartUpload={"Parts": parts},  # type: ignore[typeddict-item]
                    IfNoneMatch="*",
                )
        except ObjectStorageError as error:
            raise _multipart_error(error, self.bucket) from error.__cause__

    async def abort_multipart(self, key: str, multipart_id: str) -> None:
        """Delete the parts of an unfinished upload. One that is not open any more is not an error."""
        try:
            with _contract_errors(self.bucket):
                await asyncio.to_thread(
                    self._client.abort_multipart_upload, Bucket=self.bucket, Key=key, UploadId=multipart_id
                )
        except ObjectStorageError as error:
            if not isinstance(_multipart_error(error, self.bucket), MultipartNotFound):
                raise

    def presign_get(self, key: str, *, filename: str, expires: timedelta) -> PresignedGet:
        """A URL for one GET of the object at `key`, signed with this runtime's credentials: the holder can read
        that object and nothing else, until it expires. The response names `filename` as an attachment.

        Signing is local (no request): an object that is not there is the store's 404 when the URL is used."""
        if not timedelta(seconds=1) <= expires <= _MAX_PRESIGN:
            raise ValueError("expires must be between one second and seven days")
        if not _DOWNLOAD_NAME.fullmatch(filename):
            raise ValueError("filename must be a plain file name: letters, digits, '.', '_' and '-'")
        params = {"Bucket": self.bucket, "Key": key, "ResponseContentDisposition": f'attachment; filename="{filename}"'}
        url = self._client.generate_presigned_url("get_object", Params=params, ExpiresIn=int(expires.total_seconds()))
        return PresignedGet(url=url, expires_at=datetime.now(UTC) + expires)

    async def get(self, key: str) -> memoryview:
        """The object's bytes, held in memory: for small objects. A large one goes to a file with `download`.

        Raises `ObjectNotFound` when there is none and the caller may list the prefix, `ObjectAccessDenied`
        when this identity may not read it (or may not list, for a missing key), `ObjectStorageError` otherwise.
        """
        buffer = io.BytesIO()
        with _contract_errors(self.bucket):
            await asyncio.to_thread(self._client.download_fileobj, self.bucket, key, buffer, Config=_TRANSFER)
        return buffer.getbuffer()  # the downloaded bytes themselves: no second copy

    async def first_key(self, prefix: str) -> str | None:
        """The first key under `prefix` in the store's order (UTF-8 bytes), or None when there is none."""
        listing = await asyncio.to_thread(self._client.list_objects_v2, Bucket=self.bucket, Prefix=prefix, MaxKeys=1)
        contents = listing.get("Contents", [])
        return contents[0]["Key"] if contents else None

    async def download(self, key: str, path: Path) -> str:
        """Write the object to `path` and return its SHA-256 (hex), computed as the bytes are written.

        The object comes in 16 MiB parts, up to four at a time (as uploads go up), and is written in order:
        a download holds at most 64 MiB of parts whatever the object's size, and a process runs at most one
        download per four connections of its client's pool at once; the others wait. Every part is asked for
        at the version first seen (`If-Match` on its ETag) and must come back as exactly the bytes asked for,
        so an object replaced during the download, or a store that ignores the range, fails it instead of
        writing wrong bytes. A part whose body breaks off is fetched again, up to three times, after a pause.
        `If-Match` on GET holds on S3 and MinIO; OCI's S3 API is to be checked with the sandbox (#91).

        The bytes go to a temporary file beside `path`, which replaces `path` only once the whole object is
        there; the file then has the permissions a new file gets. On any failure or cancellation the temporary
        file is removed and `path` stays as it was. The directory of `path` must exist. Errors as for `get`,
        plus `OSError` from the local disk.

        Not boto3's `download_fileobj`: to hash in order it needs a target it cannot seek, and with one it
        stalls on objects of many parts (s3transfer 0.16).
        """
        cancelled = threading.Event()
        try:
            return await asyncio.to_thread(self._download, key, path, cancelled)
        except asyncio.CancelledError:
            cancelled.set()  # the thread stops at its next part or read, and leaves `path` as it was
            raise

    def _download(self, key: str, path: Path, cancelled: threading.Event) -> str:
        with self._downloads:
            if cancelled.is_set():
                raise ObjectStorageError(f"a download from bucket {self.bucket} was cancelled")
            with _contract_errors(self.bucket):
                head = self._client.head_object(Bucket=self.bucket, Key=key)
            size, etag = head["ContentLength"], head["ETag"]
            starts = iter(range(0, size, _PART))
            digest = hashlib.sha256()
            temporary: str | None = None
            pool: ThreadPoolExecutor | None = None
            try:
                handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
                with os.fdopen(handle, "wb") as file:
                    pool = ThreadPoolExecutor(_PARALLEL, thread_name_prefix="download")

                    def fetch(start: int) -> Future[bytearray]:
                        assert pool is not None
                        end = min(start + _PART, size)
                        return pool.submit(self._part, key, etag, (start, end, size), cancelled)

                    # At most four parts in memory: the next is asked for once the oldest is written.
                    pending = deque(fetch(start) for _, start in zip(range(_PARALLEL), starts, strict=False))
                    while pending:
                        part = pending.popleft().result()
                        file.write(part)
                        digest.update(part)
                        del part
                        if (start := next(starts, None)) is not None:
                            pending.append(fetch(start))
                if cancelled.is_set():
                    raise ObjectStorageError(f"a download from bucket {self.bucket} was cancelled")
                os.chmod(temporary, 0o666 & ~_umask())  # mkstemp makes it private to its owner
                os.replace(temporary, path)
                temporary = None
            except BaseException:
                cancelled.set()  # the parts still running stop at their next read
                raise
            finally:
                if pool is not None:
                    pool.shutdown(wait=False, cancel_futures=True)
                if temporary is not None:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(temporary)
            return digest.hexdigest()

    def _part(self, key: str, etag: str, bounds: tuple[int, int, int], cancelled: threading.Event) -> bytearray:
        """Bytes `start` to `end` (exclusive) of the object of `size` bytes at version `etag`."""
        start, end, size = bounds
        buffer = bytearray(end - start)
        view = memoryview(buffer)
        for attempt in range(1, _PART_ATTEMPTS + 1):
            if attempt > 1:
                logger.warning("object part fetched again", extra={"bucket": self.bucket, "attempt": attempt})
                time.sleep(_PAUSE * (attempt - 1))
            if cancelled.is_set():
                raise ObjectStorageError(f"a download from bucket {self.bucket} was cancelled")
            with _contract_errors(self.bucket):
                response = self._client.get_object(
                    Bucket=self.bucket, Key=key, Range=f"bytes={start}-{end - 1}", IfMatch=etag
                )
            body, filled = response["Body"], 0
            try:
                if response.get("ContentLength") != end - start or response.get("ContentRange", None) not in (
                    None,
                    f"bytes {start}-{end - 1}/{size}",
                ):
                    raise ObjectStorageError(f"the store did not send the part asked for in bucket {self.bucket}")
                while filled < len(buffer):
                    if cancelled.is_set():
                        raise ObjectStorageError(f"a download from bucket {self.bucket} was cancelled")
                    piece = body.read(min(_READ, len(buffer) - filled))
                    if not piece:
                        break  # the body ended early: fetched again
                    view[filled : filled + len(piece)] = piece
                    filled += len(piece)
            except BotoCoreError:  # the connection broke off mid-body
                if attempt == _PART_ATTEMPTS:
                    with _contract_errors(self.bucket):
                        raise  # as a contract error
                continue
            finally:
                body.close()
            if filled == len(buffer):
                return buffer
        raise ObjectStorageError(f"the store sent less than an object's part in bucket {self.bucket}")

    async def exists(self, key: str) -> bool:
        """Whether an object is at `key`. A one-key listing, not HeadObject: S3 answers HeadObject on a missing
        key with AccessDenied unless the caller may list the bucket, and a runtime may list only its prefixes."""
        listing = await asyncio.to_thread(self._client.list_objects_v2, Bucket=self.bucket, Prefix=key, MaxKeys=1)
        return any(item["Key"] == key for item in listing.get("Contents", []))

    async def list_keys(self, prefix: str) -> list[str]:
        """Every key under `prefix`, one listing page (1,000 keys) after another."""
        return await asyncio.to_thread(self._list, prefix)

    def _list(self, prefix: str) -> list[str]:
        found: list[str] = []
        for page in self._client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            found.extend(item["Key"] for item in page.get("Contents", []))
        return found

    async def delete(self, key: str) -> None:
        """Delete the object at `key`; a key with no object is not an error. On a versioned bucket this adds a
        delete marker, and the bucket's lifecycle removes the earlier version later."""
        await asyncio.to_thread(self._client.delete_object, Bucket=self.bucket, Key=key)

    async def page(self, prefix: str, more: str | None = None) -> ListingPage:
        """At most 1,000 objects whose keys start with `prefix`: the first ones, or those that `more` of the page before
        asks for. Raises `ObjectStorageError` when the store says that there are more and not how to ask for them."""
        asked = {"ContinuationToken": more} if more is not None else {}
        with _contract_errors(self.bucket):
            listing = await asyncio.to_thread(
                self._client.list_objects_v2,
                Bucket=self.bucket,
                Prefix=prefix,
                MaxKeys=1000,
                **asked,  # type: ignore[arg-type]
            )
        following = listing.get("NextContinuationToken")
        if listing.get("IsTruncated") and not following:
            raise ObjectStorageError(f"bucket {self.bucket} listed a part and did not say how to go on")
        found = [ListedObject(item["Key"], item["Size"]) for item in listing.get("Contents", [])]
        return ListingPage(found, following if listing.get("IsTruncated") else None)

    async def lingers(self, prefix: str) -> bool:
        """Whether anything is under `prefix` that a listing of objects does not show: an old version, a delete marker
        or an upload that was not finished (MinIO lists the last ones by their whole key only)."""
        with _contract_errors(self.bucket):
            versions = await asyncio.to_thread(
                self._client.list_object_versions, Bucket=self.bucket, Prefix=prefix, MaxKeys=1
            )
            uploads = await asyncio.to_thread(
                self._client.list_multipart_uploads, Bucket=self.bucket, Prefix=prefix, MaxUploads=1
            )
        truncated = versions.get("IsTruncated") or uploads.get("IsTruncated")
        return bool(versions.get("Versions") or versions.get("DeleteMarkers") or uploads.get("Uploads") or truncated)

    async def delete_many(self, keys: Sequence[str]) -> None:
        """Delete at most 1,000 objects in one request, as `delete` does each. Raises `ObjectStorageError` when the
        store kept any: the others are gone."""
        if not keys:
            return
        with _contract_errors(self.bucket):
            answer = await asyncio.to_thread(
                self._client.delete_objects,
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": key} for key in keys], "Quiet": True},
            )
        if refused := answer.get("Errors", []):
            codes = ", ".join(sorted({str(each.get("Code")) for each in refused}))
            raise ObjectStorageError(f"the store kept {len(refused)} object(s) of bucket {self.bucket}: {codes}")

    def close(self) -> None:
        self._client.close()


def _bucket(settings: Settings) -> str:
    assert settings.s3_bucket is not None, "only called when object storage is configured"
    return settings.s3_bucket


def _client(settings: Settings, config: Config) -> S3Client:
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key.get_secret_value() if settings.s3_access_key else None,
        aws_secret_access_key=settings.s3_secret_key.get_secret_value() if settings.s3_secret_key else None,
        config=config,
    )


def _umask() -> int:
    """The process's umask. Reading it means setting it, so it is set back at once."""
    mask = os.umask(0)
    os.umask(mask)
    return mask
