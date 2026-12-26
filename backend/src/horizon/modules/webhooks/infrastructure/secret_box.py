"""Signing secrets at rest: AES-256-GCM under a data key that the tenant's key wraps (08-multi-tenancy-and-security §6).
The tenant, the endpoint and the wrapped key are authenticated with it, so a stored secret opens only for its
endpoint."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.workflows.codec import TenantKeys

_NONCE = 12


@dataclass(frozen=True, slots=True)
class SealedSecret:
    data: bytes = field(repr=False)
    wrapped_key: bytes = field(repr=False)


class SecretBox:
    def __init__(self, keys: TenantKeys) -> None:
        self._keys = keys

    async def seal(self, context: TenantContext, endpoint_id: UUID, secret: str) -> SealedSecret:
        tenant = str(context.tenant_id)
        sealing = await self._keys.sealing(tenant, 1)
        nonce = os.urandom(_NONCE)
        data = sealing.aead.encrypt(nonce, secret.encode(), _bound_to(tenant, endpoint_id, sealing.wrapped))
        return SealedSecret(nonce + data, sealing.wrapped)

    async def open(self, context: TenantContext, endpoint_id: UUID, sealed: SealedSecret) -> str:
        """The secret. Raises `KeyServiceError`, or `InvalidTag` for one that was sealed for another endpoint."""
        tenant = str(context.tenant_id)
        aead = await self._keys.opening(tenant, sealed.wrapped_key)
        bound = _bound_to(tenant, endpoint_id, sealed.wrapped_key)
        return aead.decrypt(sealed.data[:_NONCE], sealed.data[_NONCE:], bound).decode()


def _bound_to(tenant: str, endpoint_id: UUID, wrapped: bytes) -> bytes:
    return b"webhook-secret\0" + tenant.encode() + b"\0" + endpoint_id.bytes + wrapped
