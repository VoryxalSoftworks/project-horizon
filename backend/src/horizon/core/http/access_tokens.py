"""Access tokens: who calls the API, from a verified OIDC token (08-multi-tenancy-and-security §2, §4.1).

This is one of the three places a `TenantContext` is minted (ADR-0016): from the claims of a token whose
signature, issuer, audience, lifetime and type were checked here. No header, path, query or body can set the
tenant. A token is accepted only when:

- its header names RS256 and a key of the issuer's JWKS. `none` and the HS* algorithms are refused before
  any key is looked up, so a public key can never serve as an HMAC secret;
- `iss` is the configured issuer, `aud` holds the API's audience, `exp`, `iat` and `sub` are present, and
  `exp` / `nbf` / `iat` hold with `LEEWAY` of clock skew;
- `typ` is `Bearer`: an ID token or a refresh token is not an access token;
- `tenant_organizations` holds exactly one organization with exactly one `tenant_id` (a UUID). The realm's
  organization mapper writes it (infra/keycloak); a user in no or several organizations is refused (choosing
  one at login is not supported yet).

Keys are verified locally: no call to the identity provider per request. The JWKS is cached in memory. A token
signed with a key not in the cache (the provider rotated its keys) refreshes it, once for all requests waiting
on it, and at most once per `REFRESH_EVERY`, so a flood of tokens with made-up key ids cannot flood the
provider. When the provider is down, the cached keys keep serving; with none yet, requests answer
`503 identity_unavailable`, not 401, since the caller did nothing wrong.

Every refusal is `401 unauthenticated` with `WWW-Authenticate: Bearer error="invalid_token"`. Why it was
refused goes to the request's span (`auth.reason`), never to the response, and the token is never logged.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
from jwt import PyJWK
from opentelemetry import trace

from horizon.core.http.errors import IdentityUnavailable, Unauthenticated
from horizon.core.tenancy import TenantContext

ALGORITHMS = ("RS256",)
LEEWAY = 30  # seconds of clock skew between the provider and the API
REFRESH_EVERY = 30.0  # seconds between JWKS fetches caused by unknown key ids
MAX_TOKEN = 8 * 1024  # bytes; a Keycloak access token is about 1.5 KiB
TENANT_CLAIM = "tenant_organizations"
INVALID_TOKEN = 'Bearer error="invalid_token"'  # noqa: S105 - an RFC 6750 challenge, not a secret


@dataclass(frozen=True, slots=True)
class Caller:
    """What a verified token says about its bearer."""

    tenant: TenantContext
    user_id: str
    roles: frozenset[str]


class _Rejected(Exception):
    """A token that is not accepted; `reason` is for the span only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AccessTokenVerifier:
    """Verifies access tokens of one issuer for one audience, with the issuer's keys cached in memory."""

    def __init__(self, *, issuer: str, audience: str, http: httpx.AsyncClient, jwks_url: str | None = None) -> None:
        self.issuer = issuer
        self.audience = audience
        self._http = http
        self._jwks_url = jwks_url
        self._keys: dict[str, PyJWK] = {}
        self._fetched_at: float | None = None  # monotonic time of the last fetch attempt
        self._refreshing: asyncio.Task[None] | None = None

    async def verify(self, authorization: str | None) -> Caller:
        """The caller of a request with this `Authorization` header. `Unauthenticated` unless it carries an
        acceptable Bearer token; `IdentityUnavailable` when no key could ever be fetched."""
        span = trace.get_current_span()
        try:
            caller = await self._verify(authorization)
        except _Rejected as rejected:
            span.set_attribute("auth.outcome", "rejected")
            span.set_attribute("auth.reason", rejected.reason)
            raise Unauthenticated("a valid access token is required", challenge=INVALID_TOKEN) from None
        span.set_attribute("auth.outcome", "accepted")
        return caller

    async def _verify(self, authorization: str | None) -> Caller:
        if authorization is None:
            raise _Rejected("missing")
        scheme, _, token = authorization.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise _Rejected("not_bearer")
        if len(token) > MAX_TOKEN:
            raise _Rejected("too_large")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError:
            raise _Rejected("malformed") from None
        if header.get("alg") not in ALGORITHMS:
            raise _Rejected("algorithm")
        kid = header.get("kid")
        if not isinstance(kid, str):
            raise _Rejected("no_key_id")
        key = await self._key(kid)
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=list(ALGORITHMS),
                audience=self.audience,
                issuer=self.issuer,
                leeway=LEEWAY,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.ExpiredSignatureError:
            raise _Rejected("expired") from None
        except jwt.InvalidAudienceError:
            raise _Rejected("audience") from None
        except jwt.InvalidIssuerError:
            raise _Rejected("issuer") from None
        except jwt.InvalidTokenError:
            raise _Rejected("invalid") from None
        if claims.get("typ") != "Bearer":
            raise _Rejected("not_an_access_token")
        return Caller(_tenant(claims), _subject(claims), self._roles(claims))

    def _roles(self, claims: Mapping[str, Any]) -> frozenset[str]:
        """The API's client roles; none when the token carries none."""
        access = claims.get("resource_access")
        client = access.get(self.audience) if isinstance(access, dict) else None
        roles = client.get("roles") if isinstance(client, dict) else None
        if not isinstance(roles, list):
            return frozenset()
        return frozenset(role for role in roles if isinstance(role, str))

    async def _key(self, kid: str) -> PyJWK:
        key = self._keys.get(kid)
        if key is not None:
            return key
        if self._fetched_at is None or time.monotonic() - self._fetched_at >= REFRESH_EVERY:
            await self.refresh()
        key = self._keys.get(kid)
        if key is not None:
            return key
        if not self._keys:
            raise IdentityUnavailable("the identity provider's keys could not be fetched")
        raise _Rejected("unknown_key")

    async def refresh(self) -> None:
        """Fetch the issuer's keys once for every caller waiting on them. A failure keeps the cached keys."""
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.create_task(self._fetch())
        # Shielded: a request that gives up does not cancel the fetch the others wait for.
        await asyncio.shield(self._refreshing)

    async def _fetch(self) -> None:
        self._fetched_at = time.monotonic()
        try:
            if self._jwks_url is None:
                discovery = await self._http.get(f"{self.issuer}/.well-known/openid-configuration")
                self._jwks_url = str(discovery.raise_for_status().json()["jwks_uri"])
            document = (await self._http.get(self._jwks_url)).raise_for_status().json()
            keys: dict[str, PyJWK] = {}
            for entry in document.get("keys", []):
                if entry.get("use", "sig") != "sig" or entry.get("alg", "RS256") not in ALGORITHMS:
                    continue  # encryption keys, other algorithms
                try:
                    keys[str(entry["kid"])] = PyJWK(entry)
                except (jwt.PyJWKError, KeyError):
                    continue
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            trace.get_current_span().set_attribute("auth.jwks_error", type(exc).__name__)
            return
        if keys:
            self._keys = keys

    @property
    def has_keys(self) -> bool:
        return bool(self._keys)


def _subject(claims: Mapping[str, Any]) -> str:
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > 255:
        raise _Rejected("subject")
    return subject


def _tenant(claims: Mapping[str, Any]) -> TenantContext:
    """The tenant of the token's single organization (ADR-0016: the only source of a request's tenant)."""
    organizations = claims.get(TENANT_CLAIM)
    if not isinstance(organizations, dict) or len(organizations) != 1:
        raise _Rejected("organizations")  # none, several, or not the mapper's shape
    (attributes,) = organizations.values()
    values = attributes.get("tenant_id") if isinstance(attributes, dict) else None
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
        raise _Rejected("tenant")
    try:
        return TenantContext(uuid.UUID(values[0]))
    except ValueError:
        raise _Rejected("tenant") from None
