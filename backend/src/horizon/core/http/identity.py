"""Who calls: the tenant, the user and the roles a request acts for.

`request_identity` verifies the request's Bearer access token (`horizon.core.http.access_tokens`, one of the
places a `TenantContext` is minted, ADR-0016) and binds the tenant for the rest of the request. In the local
environment only, a request without a token may act as the development identity (`dev_identity`). A Bearer value that
starts with `hzk_` is an API key and is only ever checked as one (`horizon.core.http.api_keys`, ADR-0024). Without
a verifier (no issuer, or no database for the keys) such requests get `401 unauthenticated`: the API fails closed. Tests
that do not exercise tokens set `request.state.identity` themselves; nothing in the application does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Request, WebSocket

from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.api_keys import ApiKeyVerifier, KeyCaller, bearer_key
from horizon.core.http.errors import IdentityUnavailable, Unauthenticated, raises
from horizon.core.permissions import Permission, permissions_for
from horizon.core.tenancy import TenantContext, use_tenant


@dataclass(frozen=True, slots=True)
class RequestIdentity:
    tenant: TenantContext
    # The identity provider's subject, or the API key's id: an opaque id, never an e-mail or a name.
    user_id: str
    roles: frozenset[str] = field(default_factory=frozenset)  # client roles of the API (08 §3)
    # The user's name, when the token carries it. Personal data: only for the user themselves, never logged.
    display_name: str | None = field(default=None, repr=False)
    # Set when an API key calls: what the key was given. A key has no roles.
    key_permissions: frozenset[Permission] | None = None

    @classmethod
    def of_key(cls, caller: KeyCaller) -> RequestIdentity:
        return cls(caller.tenant, str(caller.key_id), key_permissions=caller.permissions)

    @property
    def is_key(self) -> bool:
        return self.key_permissions is not None

    @property
    def permissions(self) -> frozenset[Permission]:
        """What the caller may do: the one answer for users and keys."""
        return permissions_for(self.roles) if self.key_permissions is None else self.key_permissions


@raises(Unauthenticated, IdentityUnavailable)
async def request_identity(request: Request) -> AsyncIterator[RequestIdentity]:
    """The caller's identity, bound as the request's tenant; `401 unauthenticated` without a valid token."""
    identity = getattr(request.state, "identity", None)
    development = getattr(request.app.state, "dev_identity", None)
    if not isinstance(identity, RequestIdentity) and "authorization" not in request.headers:
        if isinstance(development, RequestIdentity):  # local only (horizon.core.http.dev_identity)
            identity = request.state.identity = development
    if not isinstance(identity, RequestIdentity):
        identity = request.state.identity = await _verified(request)
    with use_tenant(identity.tenant):
        yield identity


async def _verified(request: Request) -> RequestIdentity:
    authorization = request.headers.get("authorization")
    key = bearer_key(authorization)
    if key is not None:
        keys = getattr(request.app.state, "key_verifier", None)
        if not isinstance(keys, ApiKeyVerifier):
            raise Unauthenticated("a valid access token is required")
        return RequestIdentity.of_key(await keys.verify(key))
    verifier = getattr(request.app.state, "token_verifier", None)
    if not isinstance(verifier, AccessTokenVerifier):
        raise Unauthenticated("a valid access token is required")
    caller = await verifier.verify(authorization)
    return RequestIdentity(caller.tenant, caller.user_id, caller.roles, caller.display_name)


async def socket_identity(socket: WebSocket, token: str | None) -> tuple[RequestIdentity, float | None]:
    """The caller of a socket whose first message brings `token`, and until when (epoch) it is accepted; None: with no
    end, which only a caller without a token has. As for a request: the same verifier, and the development identity
    only without a token. API keys are refused, since a socket shows people to each other. Unlike a request's, the
    tenant is not bound here: whoever acts for the caller passes it on. Raises Unauthenticated, IdentityUnavailable."""
    if token is None:
        for found in (getattr(socket.state, "identity", None), getattr(socket.app.state, "dev_identity", None)):
            if isinstance(found, RequestIdentity):  # tests, or local only (horizon.core.http.dev_identity)
                return found, None
    authorization = f"Bearer {token}"
    verifier = getattr(socket.app.state, "token_verifier", None)
    if token is None or bearer_key(authorization) is not None or not isinstance(verifier, AccessTokenVerifier):
        raise Unauthenticated("a valid access token is required")
    caller = await verifier.verify(authorization)
    return RequestIdentity(caller.tenant, caller.user_id, caller.roles, caller.display_name), caller.accepted_until


Identity = Annotated[RequestIdentity, Depends(request_identity)]
