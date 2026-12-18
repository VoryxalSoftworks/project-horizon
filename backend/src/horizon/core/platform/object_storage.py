"""Object storage over the S3 API, the only place boto3 is imported (ADR-0017)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import IO, TYPE_CHECKING
from urllib.parse import urlencode

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from horizon.core.settings import Settings

_MISSING_BUCKET_CODES = frozenset({"404", "NoSuchBucket", "NotFound"})
_MISSING_OBJECT_CODES = frozenset({"404", "NoSuchKey", "NotFound"})

# Objects above 16 MiB go up in 16 MiB parts, four at a time: memory per transfer stays near 64 MiB, and a
# failed part is retried alone.
_TRANSFER = TransferConfig(
    multipart_threshold=16 * 1024 * 1024, multipart_chunksize=16 * 1024 * 1024, max_concurrency=4
)


class BucketState(StrEnum):
    PRESENT = "present"
    MISSING = "missing"


# SigV4 query signatures last at most seven days; S3 refuses a longer expiry.
_MAX_PRESIGN = timedelta(days=7)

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
class PresignedGet:
    """A URL that lets its holder GET one object until `expires_at`, without credentials of their own."""

    url: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ObjectVersion:
    version_id: str
    last_modified: datetime


@dataclass(frozen=True, slots=True)
class Retention:
    """An object version's Object Lock: `COMPLIANCE` cannot be shortened or removed by anyone until `until`."""

    mode: str
    until: datetime


class ObjectAlreadyExists(Exception):
    """A write-once put found an object at the key already."""


class ObjectNotFound(Exception):
    """No object at the key. The message names the bucket only: keys hold tenant ids."""


class ObjectStorage:
    """The configured bucket on an S3-API object store (MinIO locally, S3 or OCI Object Storage deployed)."""

    def __init__(
        self, client: S3Client, bucket: str, *, object_tags: bool = True, object_retention: bool = True
    ) -> None:
        self._client = client
        self.bucket = bucket
        self._object_tags = object_tags  # off where the store's S3 API has no object tags (OCI)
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
        )

    @classmethod
    def for_probe(cls, settings: Settings) -> ObjectStorage:
        """For the readiness probe: one attempt within the probe's timeout."""
        timeout = settings.readiness_timeout_seconds
        config = Config(connect_timeout=timeout, read_timeout=timeout, retries={"max_attempts": 1})
        return cls(_client(settings, config), _bucket(settings))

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

        Where object tags are off, the tags are not sent: the lifecycle there matches key patterns instead.
        """
        extra = {"ContentType": content_type}
        if self._object_tags:
            extra["Tagging"] = urlencode(tags)
        await asyncio.to_thread(self._client.upload_fileobj, body, self.bucket, key, ExtraArgs=extra, Config=_TRANSFER)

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
        url = self._client.generate_presigned_url("put_object", Params=params, ExpiresIn=int(expires.total_seconds()))
        return PresignedPut(url=url, headers=headers, expires_at=datetime.now(UTC) + expires)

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
        """The object's bytes. Raises `ObjectNotFound` when there is none and the caller may list the prefix;
        a caller that may not list gets the store's AccessDenied (S3 hides whether the key exists)."""
        buffer = io.BytesIO()
        try:
            await asyncio.to_thread(self._client.download_fileobj, self.bucket, key, buffer, Config=_TRANSFER)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) in _MISSING_OBJECT_CODES:
                raise ObjectNotFound(f"no such object in bucket {self.bucket}") from None
            raise
        return buffer.getbuffer()  # the downloaded bytes themselves: no second copy

    async def first_key(self, prefix: str) -> str | None:
        """The first key under `prefix` in the store's order (UTF-8 bytes), or None when there is none."""
        listing = await asyncio.to_thread(self._client.list_objects_v2, Bucket=self.bucket, Prefix=prefix, MaxKeys=1)
        contents = listing.get("Contents", [])
        return contents[0]["Key"] if contents else None

    async def exists(self, key: str) -> bool:
        """Whether an object is at `key`. A one-key listing, not HeadObject: S3 answers HeadObject on a missing
        key with AccessDenied unless the caller may list the bucket, and a runtime may list only its prefixes."""
        listing = await asyncio.to_thread(self._client.list_objects_v2, Bucket=self.bucket, Prefix=key, MaxKeys=1)
        return any(item["Key"] == key for item in listing.get("Contents", []))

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
