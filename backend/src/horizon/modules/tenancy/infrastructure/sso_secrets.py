"""A provider's client secret on its way from the API to the identity worker: AES-256-GCM under a data key that the
tenant's key wraps (08-multi-tenancy-and-security §6). The tenant and the wrapped key are authenticated with it, so a
stored secret opens only for its tenant. The worker deletes it once Keycloak has it."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from horizon.core.tenancy import TenantContext
from horizon.core.workflows.codec import TenantKeys

_NONCE = 12


@dataclass(frozen=True, slots=True)
class SealedSecret:
    data: bytes = field(repr=False)
    wrapped_key: bytes = field(repr=False)


async def seal(keys: TenantKeys, context: TenantContext, secret: str) -> SealedSecret:
    tenant = str(context.tenant_id)
    sealing = await keys.sealing(tenant, 1)
    nonce = os.urandom(_NONCE)
    data = sealing.aead.encrypt(nonce, secret.encode(), _bound_to(tenant, sealing.wrapped))
    return SealedSecret(nonce + data, sealing.wrapped)


async def unseal(keys: TenantKeys, context: TenantContext, sealed: SealedSecret) -> str:
    """The secret. Raises `KeyServiceError`, or `InvalidTag` for one that was sealed for another tenant."""
    tenant = str(context.tenant_id)
    aead = await keys.opening(tenant, sealed.wrapped_key)
    bound = _bound_to(tenant, sealed.wrapped_key)
    return aead.decrypt(sealed.data[:_NONCE], sealed.data[_NONCE:], bound).decode()


def _bound_to(tenant: str, wrapped: bytes) -> bytes:
    return b"sso-client-secret\0" + tenant.encode() + b"\0" + wrapped
