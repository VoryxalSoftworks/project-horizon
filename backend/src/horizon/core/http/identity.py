"""Who calls: the tenant and the user a request acts for.

The auth layer (#11) validates the access token and puts a `RequestIdentity` on `request.state.identity`; the
request middleware is one of the three places a `TenantContext` may be minted (ADR-0016). Everything else
reads it through `request_identity`. Until the auth layer exists nothing sets it, so every `/v1` route answers
`401 unauthenticated`: the API fails closed, and tests set an identity themselves.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request

from horizon.core.http.errors import Unauthenticated
from horizon.core.tenancy import TenantContext


@dataclass(frozen=True, slots=True)
class RequestIdentity:
    tenant: TenantContext
    user_id: str  # the identity provider's subject: an opaque id, never an e-mail or a name


async def request_identity(request: Request) -> RequestIdentity:
    """The caller's identity; `401 unauthenticated` without one."""
    identity = getattr(request.state, "identity", None)
    if not isinstance(identity, RequestIdentity):
        raise Unauthenticated("a valid access token is required")
    return identity


Identity = Annotated[RequestIdentity, Depends(request_identity)]
