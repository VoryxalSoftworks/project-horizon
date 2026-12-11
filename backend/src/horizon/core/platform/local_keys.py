"""The `local` key service: AES-256-GCM key wrapping with one key from the settings.

Only for the local environments (`local`, `ci`, `preview`), where there is no KMS; the settings refuse it
anywhere else. It behaves like the cloud adapters: a fresh data key per call, the key reference bound to
the wrapped key as associated data, and any tampering detected.
"""

from __future__ import annotations

import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from horizon.core.platform.key_service import DataKey, KeyServiceError

_VERSION = b"\x01"  # wrapped-key format, so the scheme can change without ambiguity
_NONCE_BYTES = 12
_KEY_BYTES = 32


def _context(key_ref: str) -> bytes:
    # Authenticates the format version and the key reference together with the wrapped key.
    return _VERSION + b"horizon:key_ref=" + key_ref.encode()


class LocalKeyService:
    def __init__(self, key: bytes) -> None:
        if len(key) != _KEY_BYTES:
            raise ValueError("the local key must be 32 bytes")
        self._aead = AESGCM(key)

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
