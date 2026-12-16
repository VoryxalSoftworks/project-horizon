"""Object storage over the S3 API, the only place boto3 is imported (ADR-0017)."""

from __future__ import annotations

import asyncio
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


class ObjectNotFound(Exception):
    """No object at the key. The message names the bucket only: keys hold tenant ids."""


class ObjectStorage:
    """The configured bucket on an S3-API object store (MinIO locally, S3 or OCI Object Storage deployed)."""

    def __init__(self, client: S3Client, bucket: str, *, object_tags: bool = True) -> None:
        self._client = client
        self.bucket = bucket
        self._object_tags = object_tags  # off where the store's S3 API has no object tags (OCI)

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
        return cls(_client(settings, config), _bucket(settings), object_tags=settings.object_tags)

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

    async def exists(self, key: str) -> bool:
        """Whether an object is at `key`. A one-key listing, not HeadObject: S3 answers HeadObject on a missing
        key with AccessDenied unless the caller may list the bucket, and a runtime may list only its prefixes."""
        listing = await asyncio.to_thread(self._client.list_objects_v2, Bucket=self.bucket, Prefix=key, MaxKeys=1)
        return any(item["Key"] == key for item in listing.get("Contents", []))

    async def list_keys(self, prefix: str) -> list[str]:
        """Every key under `prefix`, one listing page (1,000 keys) after another."""
        return await asyncio.to_thread(self._list, prefix, delimiter=None)

    async def list_prefixes(self, prefix: str) -> list[str]:
        """The next level of prefixes under `prefix` (each ends with `/`), as S3 groups keys by `/`."""
        return await asyncio.to_thread(self._list, prefix, delimiter="/")

    def _list(self, prefix: str, *, delimiter: str | None) -> list[str]:
        found: list[str] = []
        arguments: dict[str, str] = {"Bucket": self.bucket, "Prefix": prefix}
        if delimiter is not None:
            arguments["Delimiter"] = delimiter
        for page in self._client.get_paginator("list_objects_v2").paginate(**arguments):  # type: ignore[arg-type]
            if delimiter is None:
                found.extend(item["Key"] for item in page.get("Contents", []))
            else:
                found.extend(item["Prefix"] for item in page.get("CommonPrefixes", []))
        return found

    async def delete(self, key: str) -> None:
        """Delete the object at `key`; a key with no object is not an error. On a versioned bucket this adds a
        delete marker, and the bucket's lifecycle removes the earlier version later."""
        await asyncio.to_thread(self._client.delete_object, Bucket=self.bucket, Key=key)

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
