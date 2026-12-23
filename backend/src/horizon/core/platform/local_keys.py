"""The `local` key service: AES-256-GCM key wrapping with one key from the settings.

Only for the local environments (`local`, `ci`, `preview`), where there is no KMS; the settings refuse it
anywhere else. It behaves like the cloud adapters: a fresh data key per call, the key reference bound to
the wrapped key as associated data, and any tampering detected.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from horizon.core.platform.key_service import DataKey, KeyServiceError

_VERSION = b"\x01"  # wrapped-key format, so the scheme can change without ambiguity
_NONCE_BYTES = 12
_KEY_BYTES = 32
_MAX_MESSAGE = 4096  # as KMS GenerateMac, so the local adapter refuses what the cloud ones would


def _mac_input(key_ref: str, message: bytes) -> bytes:
    ref = key_ref.encode()
    if len(ref) > 256:
        raise KeyServiceError("a key reference is at most 256 bytes")
    return len(ref).to_bytes(2, "big") + ref + message  # the key reference is bound, length-prefixed


def _context(key_ref: str) -> bytes:
    # Authenticates the format version and the key reference together with the wrapped key.
    return _VERSION + b"horizon:key_ref=" + key_ref.encode()


class LocalKeyService:
    def __init__(self, key: bytes) -> None:
        if len(key) != _KEY_BYTES:
            raise ValueError("the local key must be 32 bytes")
        self._aead = AESGCM(key)
        # A separate key for MACs, derived from the same secret: no key serves two algorithms.
        self._mac_key = HKDF(algorithm=hashes.SHA256(), length=_KEY_BYTES, salt=None, info=b"horizon/mac/v1").derive(
            key
        )

    async def generate_data_key(self, key_ref: str) -> DataKey:
        plaintext = os.urandom(_KEY_BYTES)
        nonce = os.urandom(_NONCE_BYTES)
        wrapped = _VERSION + nonce + self._aead.encrypt(nonce, plaintext, _context(key_ref))
        return DataKey(plaintext, wrapped)

    async def decrypt_data_key(self, key_ref: str, wrapped: bytes) -> bytes:
        version, nonce, sealed = wrapped[:1], wrapped[1 : 1 + _NONCE_BYTES], wrapped[1 + _NONCE_BYTES :]
        if version != _VERSION or len(nonce) != _NONCE_BYTES:
            raise KeyServiceError("not a wrapped data key")
        try:
            return self._aead.decrypt(nonce, sealed, _context(key_ref))
        except InvalidTag:
            raise KeyServiceError("the data key does not unwrap under this key reference") from None

    async def sign(self, key_ref: str, message: bytes) -> bytes:
        if len(message) > _MAX_MESSAGE:
            raise KeyServiceError("a MAC message is at most 4 KiB")
        return hmac.new(self._mac_key, _mac_input(key_ref, message), hashlib.sha256).digest()

    async def verify(self, key_ref: str, message: bytes, mac: bytes) -> bool:
        if len(message) > _MAX_MESSAGE:
            return False
        expected = hmac.new(self._mac_key, _mac_input(key_ref, message), hashlib.sha256).digest()
        return hmac.compare_digest(expected, mac)


class LocalTenantKeys:
    """Tenant keys of the local key service: names only, which it binds to what they wrap. There is nothing to
    create, so this proves that the tenant's reference wraps and unwraps a data key."""

    def __init__(self, keys: LocalKeyService) -> None:
        self._keys = keys

    async def ensure_key(self, key_ref: str, tenant_id: UUID) -> None:
        if str(tenant_id) not in key_ref:
            raise KeyServiceError("the key reference names another tenant")
        made = await self._keys.generate_data_key(key_ref)
        if await self._keys.decrypt_data_key(key_ref, made.wrapped) != made.plaintext:
            raise KeyServiceError("the local key service does not unwrap what it wrapped")
