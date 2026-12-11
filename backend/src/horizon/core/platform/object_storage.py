"""Object storage over the S3 API, the only place boto3 is imported (ADR-0017)."""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

    from horizon.core.settings import Settings

_MISSING_BUCKET_CODES = frozenset({"404", "NoSuchBucket", "NotFound"})


class BucketState(StrEnum):
    PRESENT = "present"
    MISSING = "missing"


class ObjectStorage:
    """The configured bucket on an S3-API object store (MinIO locally, S3 or OCI Object Storage deployed)."""

    def __init__(self, client: S3Client, bucket: str) -> None:
        self._client = client
        self.bucket = bucket

    @classmethod
    def from_settings(cls, settings: Settings) -> ObjectStorage:
        assert settings.s3_bucket is not None, "only called when object storage is configured"
        timeout = settings.readiness_timeout_seconds
        client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key.get_secret_value() if settings.s3_access_key else None,
            aws_secret_access_key=settings.s3_secret_key.get_secret_value() if settings.s3_secret_key else None,
            config=Config(connect_timeout=timeout, read_timeout=timeout, retries={"max_attempts": 1}),
        )
        return cls(client, settings.s3_bucket)

    async def bucket_state(self) -> BucketState:
        """`PRESENT` or `MISSING`. Raises when the store is unreachable or rejects the credentials."""
        try:
            await asyncio.to_thread(self._client.head_bucket, Bucket=self.bucket)
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code")) in _MISSING_BUCKET_CODES:
                return BucketState.MISSING
            raise
        return BucketState.PRESENT

    def close(self) -> None:
        self._client.close()
