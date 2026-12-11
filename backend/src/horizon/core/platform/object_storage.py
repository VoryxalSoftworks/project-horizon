"""Object storage over the S3 API, the only place boto3 is imported (ADR-0017)."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Mapping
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
