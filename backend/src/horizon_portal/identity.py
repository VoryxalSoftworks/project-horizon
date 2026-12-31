"""Who calls the portal, and for which customer (ADR-0036, 08-multi-tenancy-and-security §4.1).

A caller is a person of a supplier: a token of the realm `horizon-suppliers`, for the audience `horizon-portal`, issued
to the portal's own web client. The customers' realm and the platform's are other issuers, so no realm's tokens open
another's door. There is no API key, no role and no development identity here.

`person` answers who it is. Which customers let them in, and whether they still do, only the database says, at every
statement. `tenant_context` is the portal's one place that makes a tenant context, from the id in the path.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Annotated, Any
from uuid import UUID

import httpx
from fastapi import Depends, Request

from horizon.core.http.access_tokens import TokenRejected, TokenVerifier, token_subject
from horizon.core.http.errors import IdentityUnavailable, Unauthenticated, raises
from horizon.core.portal_context import portal_context
from horizon.core.tenancy import TenantContext, use_tenant


class SupplierTokenVerifier(TokenVerifier[str]):
    """Answers with the account's id."""

    def __init__(
        self, *, issuer: str, audience: str, client_id: str, http: httpx.AsyncClient, jwks_url: str | None = None
    ) -> None:
        super().__init__(issuer=issuer, audience=audience, http=http, jwks_url=jwks_url)
        self._client_id = client_id

    def _caller(self, claims: Mapping[str, Any]) -> str:
        if claims.get("azp") != self._client_id:  # the realm's built-in clients ask for no second factor of ours
            raise TokenRejected("client")
        return token_subject(claims)


@raises(Unauthenticated, IdentityUnavailable)
async def person(request: Request) -> str:
    """The id of the account that calls."""
    verifier = request.app.state.token_verifier
    if not isinstance(verifier, SupplierTokenVerifier):
        raise Unauthenticated("a valid access token is required")
    return await verifier.verify(request.headers.get("authorization"))


Person = Annotated[str, Depends(person)]


async def tenant_context(tenant_id: UUID, _: Person) -> AsyncIterator[TenantContext]:
    """The context of the customer in the path, bound for the rest of the request. The person is verified first."""
    with use_tenant(portal_context(tenant_id)) as context:
        yield context


Tenant = Annotated[TenantContext, Depends(tenant_context)]
