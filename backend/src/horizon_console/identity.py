"""Who calls the console, and for which tenant (ADR-0031, 08-multi-tenancy-and-security §4.1).

A caller is a person of the Horizon team: a token of the realm `horizon-platform`, for the audience `horizon-console`,
issued to the console's own web client, with the role `platform-admin`. The customers' realm is another issuer, so
neither realm's tokens open the other's door. There is no API key and no development identity here.

The client matters: every Keycloak realm has built-in clients, and a token of one of those did not necessarily come
from the sign-in that asks for a security key.

`tenant_context` is the console's one place that makes a tenant context, from the id in the path. What vouches for it
is the verified platform admin, not a credential of the tenant.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

import httpx
from fastapi import Depends, Request

from horizon.core.http.access_tokens import TokenRejected, TokenVerifier, token_subject
from horizon.core.http.errors import Forbidden, IdentityUnavailable, Unauthenticated, raises
from horizon.core.operator import operator_context
from horizon.core.tenancy import TenantContext, use_tenant
from horizon.modules.audit.api import Actor

PLATFORM_ADMIN = "platform-admin"


@dataclass(frozen=True, slots=True)
class PlatformUser:
    """Someone with an account in the platform's realm. Only `PLATFORM_ADMIN` opens anything."""

    subject: str
    roles: frozenset[str]


class PlatformTokenVerifier(TokenVerifier[PlatformUser]):
    def __init__(
        self, *, issuer: str, audience: str, client_id: str, http: httpx.AsyncClient, jwks_url: str | None = None
    ) -> None:
        super().__init__(issuer=issuer, audience=audience, http=http, jwks_url=jwks_url)
        self._client_id = client_id

    def _caller(self, claims: Mapping[str, Any]) -> PlatformUser:
        if claims.get("azp") != self._client_id:
            raise TokenRejected("client")
        return PlatformUser(token_subject(claims), self._roles(claims))


@raises(Unauthenticated, Forbidden, IdentityUnavailable)
async def platform_admin(request: Request) -> PlatformUser:
    """The platform admin who calls: 401 without an accepted token, 403 without the role."""
    verifier = request.app.state.token_verifier
    if not isinstance(verifier, PlatformTokenVerifier):
        raise Unauthenticated("a valid access token is required")
    user = await verifier.verify(request.headers.get("authorization"))
    if PLATFORM_ADMIN not in user.roles:
        raise Forbidden("this needs the role platform-admin")
    return user


PlatformAdmin = Annotated[PlatformUser, Depends(platform_admin)]


async def request_actor(user: PlatformAdmin) -> Actor:
    return Actor.platform_admin(user.subject)


Caller = Annotated[Actor, Depends(request_actor)]


async def tenant_context(tenant_id: UUID, _: PlatformAdmin) -> AsyncIterator[TenantContext]:
    """The context of the tenant in the path, bound for the rest of the request. The admin is verified first."""
    with use_tenant(operator_context(tenant_id)) as context:
        yield context


Tenant = Annotated[TenantContext, Depends(tenant_context)]
