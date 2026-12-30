"""Envelope encryption and message authentication: the `KeyService` port and the adapter the settings select
(13-hosting-substrates §3).

A data key encrypts data in the process; the key service only wraps and unwraps data keys under a key it
holds, so the wrapping key never leaves it. `key_ref` names the wrapping key (a tenant's key, or the
environment's) and is bound to the wrapped key: a data key unwraps only under the reference it was made for.

It also authenticates short messages (HMAC-SHA-256) under a MAC key it holds; signed tenant grants use it
(horizon.core.grants).

A third port, `MessageSigner`, signs with a private key that never leaves the service, for readers that hold only the
public key: the job plans of Bridge Agents (`HORIZON_PLAN_KEY`, #507). Only the API builds it.

Adapters, selected by `HORIZON_KEY_SERVICE`:
- `local`: AES-256-GCM with a key from the settings, for the local environments only (local_keys.py).
- `aws-kms`: AWS KMS (aws_kms.py).
Unset means not configured. The OCI Vault adapter is #166.

Creating tenants' keys is a port of its own, `TenantKeyProvisioner`: only the operator job and the provisioner hold it,
and what they run as cannot use a key, so no process both creates and uses them (08 §6).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

if TYPE_CHECKING:
    from horizon.core.platform.aws_kms import AwsKmsKeyService
    from horizon.core.platform.local_keys import LocalKeyService
    from horizon.core.settings import Settings


# Below the database's statement and idle-in-transaction timeouts (30 s and 60 s).
KEY_TIMEOUT = 25.0

logger = logging.getLogger("horizon.keys")


class KeyServiceError(Exception):
    """A data key could not be made or unwrapped. The message never holds key material."""


@dataclass(frozen=True, slots=True)
class DataKey:
    plaintext: bytes = field(repr=False)  # use, then drop; never store or log it
    wrapped: bytes  # safe to store next to the data it encrypts


class KeyService(Protocol):
    async def generate_data_key(self, key_ref: str) -> DataKey:
        """A new 256-bit data key, in plaintext and wrapped under `key_ref`."""
        ...

    async def decrypt_data_key(self, key_ref: str, wrapped: bytes) -> bytes:
        """The plaintext of a data key wrapped under `key_ref`. Raises `KeyServiceError` otherwise."""
        ...

    async def sign(self, key_ref: str, message: bytes) -> bytes:
        """The HMAC-SHA-256 of `message` (at most 4 KiB) under the MAC key `key_ref`."""
        ...

    async def verify(self, key_ref: str, message: bytes, mac: bytes) -> bool:
        """Whether `mac` authenticates `message` under `key_ref`. False for a wrong MAC; raises
        `KeyServiceError` only when the key service cannot answer, so the caller may retry."""
        ...


class MessageSigner(Protocol):
    async def sign_message(self, key_ref: str, message: bytes) -> bytes:
        """The ECDSA P-256 signature (DER) of the SHA-256 of `message`, under the private key `key_ref`."""
        ...

    async def public_key(self, key_ref: str) -> bytes:
        """The public key of `key_ref`, in DER (SubjectPublicKeyInfo)."""
        ...


class TenantKeyProvisioner(Protocol):
    async def ensure_key(self, key_ref: str, tenant_id: UUID) -> None:
        """Make the tenant's key, which `key_ref` then names, unless it exists. Safe to repeat. Raises
        `KeyServiceError` when it could not, or when what `key_ref` names is not a working key of the tenant."""
        ...


def tenant_key_creator(settings: Settings) -> Callable[[UUID], Awaitable[None]]:
    """What makes a tenant's key in the configured key service, under the reference the payload codec will use.
    It gives up after `KEY_TIMEOUT`, since tenant provisioning waits for it inside a database transaction.

    Raises `SettingsError` where the settings name no key service or no pattern: a tenant without a key could run no
    workflow. Sandbox is the exception until its key service exists (#166): it runs no workflow, and creating the
    tenant again then makes its key."""
    from horizon.core.settings import SettingsError

    pattern = settings.tenant_key_pattern
    if settings.environment == "sandbox" and settings.key_service is None:

        async def none(tenant_id: UUID) -> None:
            logger.warning("the tenant has no key: this environment has no key service yet")

        return none
    if settings.key_service is None or pattern is None:
        raise SettingsError("a tenant gets its own key; set HORIZON_KEY_SERVICE and HORIZON_TENANT_KEY_PATTERN")
    provisioner: TenantKeyProvisioner
    match settings.key_service:
        case "local":
            from horizon.core.platform.local_keys import LocalKeyService, LocalTenantKeys

            provisioner = LocalTenantKeys(LocalKeyService(settings.local_key_bytes))
        case "aws-kms":
            from horizon.core.platform.aws_kms import AwsKmsTenantKeys

            provisioner = AwsKmsTenantKeys.from_settings(settings)

    async def create(tenant_id: UUID) -> None:
        try:
            async with asyncio.timeout(KEY_TIMEOUT):
                await provisioner.ensure_key(pattern.replace("{tenant_id}", str(tenant_id)), tenant_id)
        except TimeoutError:
            raise KeyServiceError("the key service did not make the tenant's key in time") from None

    return create


def message_signer_from_settings(settings: Settings) -> MessageSigner | None:
    """What signs with the environment's asymmetric keys; None when no key service is configured."""
    return _adapter(settings)


def key_service_from_settings(settings: Settings) -> KeyService | None:
    """The configured adapter, or None when no key service is configured. Imports only the selected one."""
    return _adapter(settings)


def _adapter(settings: Settings) -> LocalKeyService | AwsKmsKeyService | None:
    match settings.key_service:
        case None:
            return None
        case "local":
            from horizon.core.platform.local_keys import LocalKeyService

            return LocalKeyService(settings.local_key_bytes)
        case "aws-kms":
            from horizon.core.platform.aws_kms import AwsKmsKeyService

            return AwsKmsKeyService.from_settings(settings)
