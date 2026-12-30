"""The `aws-kms` key service: data keys from AWS KMS (`aws-managed` substrate, per-tenant keys), MACs under an HMAC_256
KMS key and signatures with an ECC_NIST_P256 one, which never leave KMS. `AwsKmsTenantKeys` creates the tenants' keys,
for the operator job and the provisioner only."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from horizon.core.platform.key_service import DataKey, KeyServiceError

if TYPE_CHECKING:
    from mypy_boto3_kms import KMSClient

    from horizon.core.settings import Settings

logger = logging.getLogger("horizon.keys")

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

    async def sign_message(self, key_ref: str, message: bytes) -> bytes:
        # The digest, not the message: KMS takes at most 4 KiB of one, and ECDSA signs the digest either way.
        digest = hashlib.sha256(message).digest()
        try:
            response = await asyncio.to_thread(
                self._client.sign,
                KeyId=key_ref,
                Message=digest,
                MessageType="DIGEST",
                SigningAlgorithm="ECDSA_SHA_256",
            )
        except (BotoCoreError, ClientError) as exc:
            raise KeyServiceError(f"KMS could not sign a message: {type(exc).__name__}") from exc
        return response["Signature"]

    async def public_key(self, key_ref: str) -> bytes:
        try:
            response = await asyncio.to_thread(self._client.get_public_key, KeyId=key_ref)
        except (BotoCoreError, ClientError) as exc:
            raise KeyServiceError(f"KMS could not read a public key: {type(exc).__name__}") from exc
        return response["PublicKey"]


# The tags of a tenant's key. The IAM policies and the environment's Terraform (tenant_keys.tf) read them too.
ENVIRONMENT_TAG = "horizon:environment"
TENANT_TAG = "horizon:tenant_id"
ROTATION_DAYS = 365
# KMS is eventually consistent: for a moment, a key just made may not be found.
NEW_KEY_ATTEMPTS = 6
NEW_KEY_WAIT = 1.0  # seconds


class AwsKmsTenantKeys:
    """Creates each tenant's symmetric KMS key, as the operator job.

    The alias comes last, so an alias always names a finished key: with its policy, its tags and its rotation. A
    call that stops before it leaves a key no reference names, which holds no data, and the next call makes another.
    A failed call logs the id of the key it left; a process that ends, or an answer that never came, leaves one that
    only its tags and its missing alias tell.
    """

    def __init__(self, client: KMSClient, environment: str, policy: str, *, wait: float = NEW_KEY_WAIT) -> None:
        self._client = client
        self._environment = environment
        self._policy = policy  # of every tenant key, with `{tenant_id}` where the tenant's id goes
        self._wait = wait

    @classmethod
    def from_settings(cls, settings: Settings) -> AwsKmsTenantKeys:
        from horizon.core.settings import SettingsError

        if settings.tenant_key_policy is None:
            raise SettingsError(
                "a tenant's KMS key needs its policy; set HORIZON_TENANT_KEY_POLICY to the environment's Terraform "
                "output tenant_key_policy"
            )
        # Short: tenant provisioning waits for this inside its database transaction.
        retries = Config(retries={"mode": "standard", "max_attempts": 2}, connect_timeout=3, read_timeout=5)
        client = boto3.client("kms", region_name=settings.kms_region, config=retries)
        return cls(client, settings.environment, settings.tenant_key_policy)

    async def ensure_key(self, key_ref: str, tenant_id: UUID) -> None:
        policy = self._policy.replace("{tenant_id}", str(tenant_id))
        if not key_ref.startswith("alias/") or str(tenant_id) not in key_ref:
            raise KeyServiceError("a tenant's KMS key is named by an alias that holds the tenant's id")
        if json.dumps(key_ref) not in policy:  # the runtimes could never use the key
            raise KeyServiceError("the key policy and HORIZON_TENANT_KEY_PATTERN name different keys")
        if await self._existing(key_ref, tenant_id) is not None:
            return
        key_id = await self._create(policy, tenant_id)
        try:
            await self._call_new(self._client.enable_key_rotation, KeyId=key_id, RotationPeriodInDays=ROTATION_DAYS)
            await self._call_new(self._client.create_alias, AliasName=key_ref, TargetKeyId=key_id)
        except (BotoCoreError, ClientError) as exc:
            # The alias may be there after all: made by a call whose answer was lost, or meanwhile by another call.
            # The key it names is the tenant's, so it is never logged as unused.
            try:
                named = await self._existing(key_ref, tenant_id)
            except KeyServiceError:
                logger.warning("a KMS key may be unused: check that no alias names it", extra={"key_id": key_id})
                raise
            if named != key_id:
                logger.warning("a KMS key was made and no alias names it", extra={"key_id": key_id})
            if named is None:
                raise KeyServiceError(f"KMS could not finish the tenant's key: {_code(exc)}") from exc

    async def _existing(self, key_ref: str, tenant_id: UUID) -> str | None:
        """The id of the tenant's key, or None when the alias does not exist. Raises when the alias names anything
        else, or a key that does not work."""
        try:
            described = (await asyncio.to_thread(self._client.describe_key, KeyId=key_ref))["KeyMetadata"]
        except (BotoCoreError, ClientError) as exc:
            if _code(exc) == "NotFoundException":
                return None
            raise KeyServiceError(f"KMS could not look the tenant's key up: {_code(exc)}") from exc
        if (described.get("KeyState"), described.get("KeySpec"), described.get("KeyUsage")) != (
            "Enabled",
            "SYMMETRIC_DEFAULT",
            "ENCRYPT_DECRYPT",
        ):
            raise KeyServiceError("the tenant's alias names a key that is disabled, being deleted or of another kind")
        try:
            listed = await asyncio.to_thread(self._client.list_resource_tags, KeyId=described["KeyId"])
        except (BotoCoreError, ClientError) as exc:
            raise KeyServiceError(f"KMS could not read the tenant's key: {_code(exc)}") from exc
        tags = {tag["TagKey"]: tag["TagValue"] for tag in listed["Tags"]}
        if (tags.get(ENVIRONMENT_TAG), tags.get(TENANT_TAG)) != (self._environment, str(tenant_id)):
            raise KeyServiceError("the tenant's alias names a key that is not tagged as this tenant's")
        return described["KeyId"]

    async def _create(self, policy: str, tenant_id: UUID) -> str:
        try:
            made = await asyncio.to_thread(
                self._client.create_key,
                Description=f"horizon {self._environment} tenant key",
                KeySpec="SYMMETRIC_DEFAULT",
                KeyUsage="ENCRYPT_DECRYPT",
                Policy=policy,
                Tags=[
                    {"TagKey": ENVIRONMENT_TAG, "TagValue": self._environment},
                    {"TagKey": TENANT_TAG, "TagValue": str(tenant_id)},
                ],
            )
        except (BotoCoreError, ClientError) as exc:
            raise KeyServiceError(f"KMS could not create the tenant's key: {_code(exc)}") from exc
        return made["KeyMetadata"]["KeyId"]

    async def _call_new(self, call: Callable[..., Any], **arguments: object) -> None:
        """`call` on a key just made, repeated while KMS does not find the key yet."""
        for attempt in range(1, NEW_KEY_ATTEMPTS + 1):
            try:
                await asyncio.to_thread(call, **arguments)
                return
            except ClientError as exc:
                if _code(exc) != "NotFoundException" or attempt == NEW_KEY_ATTEMPTS:
                    raise
            await asyncio.sleep(self._wait)


def _code(exc: BotoCoreError | ClientError) -> str:
    """What went wrong, without the message: it may name ARNs."""
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code") or "ClientError")
    return type(exc).__name__
