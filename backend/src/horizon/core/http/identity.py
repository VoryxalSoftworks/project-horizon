"""Who calls: the tenant, the user and the roles a request acts for.

`request_identity` verifies the request's Bearer access token (`horizon.core.http.access_tokens`, one of the
places a `TenantContext` is minted, ADR-0016) and binds the tenant for the rest of the request. In the local
environment only, a request without a token may act as the development identity (`dev_identity`). Without
a verifier (no issuer configured) every `/v1` route answers `401 unauthenticated`: the API fails closed. Tests
that do not exercise tokens set `request.state.identity` themselves; nothing in the application does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Request

from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.errors import IdentityUnavailable, Unauthenticated, raises
from horizon.core.tenancy import TenantContext, use_tenant


@dataclass(frozen=True, slots=True)
class RequestIdentity:
    tenant: TenantContext
    user_id: str  # the identity provider's subject: an opaque id, never an e-mail or a name
    roles: frozenset[str] = field(default_factory=frozenset)  # client roles of the API (08 §3)
    # The user's name, when the token carries it. Personal data: only for the user themselves, never logged.
    display_name: str | None = field(default=None, repr=False)


@raises(Unauthenticated, IdentityUnavailable)
async def request_identity(request: Request) -> AsyncIterator[RequestIdentity]:
    """The caller's identity, bound as the request's tenant; `401 unauthenticated` without a valid token."""
    identity = getattr(request.state, "identity", None)
    development = getattr(request.app.state, "dev_identity", None)
    if not isinstance(identity, RequestIdentity) and "authorization" not in request.headers:
        if isinstance(development, RequestIdentity):  # local only (horizon.core.http.dev_identity)
            identity = request.state.identity = development
    if not isinstance(identity, RequestIdentity):
        verifier = getattr(request.app.state, "token_verifier", None)
        if not isinstance(verifier, AccessTokenVerifier):
            raise Unauthenticated("a valid access token is required")
        caller = await verifier.verify(request.headers.get("authorization"))
        identity = RequestIdentity(caller.tenant, caller.user_id, caller.roles, caller.display_name)
        request.state.identity = identity
    with use_tenant(identity.tenant):
        yield identity


Identity = Annotated[RequestIdentity, Depends(request_identity)]
