"""The `aws-kms` key service: data keys from AWS KMS (`aws-managed` substrate, per-tenant keys), and MACs
under an HMAC_256 KMS key, which never leaves KMS."""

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


# The MAC does not match: a wrong message, not an outage. Anything else (a missing or misconfigured key,
# throttling) is an error the caller sees, so a configuration mistake is not mistaken for a forged grant.
_WRONG_MAC = frozenset({"KMSInvalidMacException"})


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

    async def sign(self, key_ref: str, message: bytes) -> bytes:
        try:
            response = await asyncio.to_thread(
                self._client.generate_mac, KeyId=key_ref, Message=message, MacAlgorithm="HMAC_SHA_256"
            )
        except (BotoCoreError, ClientError) as exc:
            raise KeyServiceError(f"KMS could not make a MAC: {type(exc).__name__}") from exc
        return response["Mac"]

    async def verify(self, key_ref: str, message: bytes, mac: bytes) -> bool:
        try:
            response = await asyncio.to_thread(
                self._client.verify_mac, KeyId=key_ref, Message=message, Mac=mac, MacAlgorithm="HMAC_SHA_256"
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _WRONG_MAC:
                return False
            raise KeyServiceError(f"KMS could not check a MAC: {type(exc).__name__}") from exc
        except BotoCoreError as exc:
            raise KeyServiceError(f"KMS could not check a MAC: {type(exc).__name__}") from exc
        return bool(response["MacValid"])
