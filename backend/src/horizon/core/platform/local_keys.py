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
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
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


# The order of P-256's group: a private key is a number from 1 to one less.
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


class LocalKeyService:
    def __init__(self, key: bytes) -> None:
        if len(key) != _KEY_BYTES:
            raise ValueError("the local key must be 32 bytes")
        self._key = key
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

    def _private_key(self, key_ref: str) -> ec.EllipticCurvePrivateKey:
        """The same key each time for `key_ref`, and another one for any other reference."""
        info = b"horizon/ecdsa-p256/v1" + _mac_input(key_ref, b"")
        # 16 bytes more than the order has, so that the remainder favours no key.
        derived = HKDF(algorithm=hashes.SHA256(), length=_KEY_BYTES + 16, salt=None, info=info).derive(self._key)
        return ec.derive_private_key(int.from_bytes(derived, "big") % (_P256_ORDER - 1) + 1, ec.SECP256R1())

    async def sign_message(self, key_ref: str, message: bytes) -> bytes:
        return self._private_key(key_ref).sign(message, ec.ECDSA(hashes.SHA256()))

    async def public_key(self, key_ref: str) -> bytes:
        public = self._private_key(key_ref).public_key()
        return public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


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
