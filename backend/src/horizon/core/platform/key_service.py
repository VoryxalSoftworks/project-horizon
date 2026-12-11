"""Envelope encryption: the `KeyService` port and the adapter the settings select (13-hosting-substrates §3).

A data key encrypts data in the process; the key service only wraps and unwraps data keys under a key it
holds, so the wrapping key never leaves it. `key_ref` names the wrapping key (a tenant's key, or the
environment's) and is bound to the wrapped key: a data key unwraps only under the reference it was made for.

Adapters, selected by `HORIZON_KEY_SERVICE`:
- `local`: AES-256-GCM with a key from the settings, for the local environments only (local_keys.py).
- `aws-kms`: AWS KMS (aws_kms.py).
Unset means not configured. The OCI Vault adapter is #166.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from horizon.core.settings import Settings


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


def key_service_from_settings(settings: Settings) -> KeyService | None:
    """The configured adapter, or None when no key service is configured. Imports only the selected one."""
    match settings.key_service:
        case None:
            return None
        case "local":
            from horizon.core.platform.local_keys import LocalKeyService

            return LocalKeyService(settings.local_key_bytes)
        case "aws-kms":
            from horizon.core.platform.aws_kms import AwsKmsKeyService

            return AwsKmsKeyService.from_settings(settings)
