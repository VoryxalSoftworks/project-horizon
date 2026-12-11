"""The `aws-kms` key service: data keys from AWS KMS (`aws-managed` substrate, per-tenant keys)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from horizon.core.platform.key_service import DataKey, KeyServiceError

if TYPE_CHECKING:
    from mypy_boto3_kms import KMSClient

    from horizon.core.settings import Settings


def _context(key_ref: str) -> dict[str, str]:
    # KMS binds the encryption context to the ciphertext, like the local adapter's associated data.
    return {"horizon:key_ref": key_ref}


class AwsKmsKeyService:
    def __init__(self, client: KMSClient) -> None:
        self._client = client

    @classmethod
    def from_settings(cls, settings: Settings) -> AwsKmsKeyService:
        # Credentials come from the pod's workload identity; the region from the settings or the environment.
        config = Config(retries={"mode": "standard", "max_attempts": 3})
        return cls(boto3.client("kms", region_name=settings.kms_region, config=config))

    async def generate_data_key(self, key_ref: str) -> DataKey:
        try:
            response = await asyncio.to_thread(
                self._client.generate_data_key, KeyId=key_ref, KeySpec="AES_256", EncryptionContext=_context(key_ref)
            )
        except (BotoCoreError, ClientError) as exc:
            raise KeyServiceError(f"KMS could not make a data key: {type(exc).__name__}") from exc
        return DataKey(response["Plaintext"], response["CiphertextBlob"])

    async def decrypt_data_key(self, key_ref: str, wrapped: bytes) -> bytes:
        try:
            response = await asyncio.to_thread(
                self._client.decrypt, KeyId=key_ref, CiphertextBlob=wrapped, EncryptionContext=_context(key_ref)
            )
        except (BotoCoreError, ClientError) as exc:
            raise KeyServiceError(f"KMS could not unwrap the data key: {type(exc).__name__}") from exc
        return response["Plaintext"]
