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
  organization mapper writes it (infra/keycloak) for the organization chosen at sign-in (08 §2); a token naming
  no or several organizations is refused;
- `idp`, which a sign-in through a tenant's own identity provider adds, is that organization's alias.

Keys are verified locally: no call to the identity provider per request. The JWKS is cached in memory. A token
signed with a key not in the cache (the provider rotated its keys) refreshes it, once for all requests waiting
on it, and at most once per `REFRESH_EVERY`, so a flood of tokens with made-up key ids cannot flood the
provider. Keys older than `MAX_KEY_AGE` are refreshed in the background, so a key the provider withdrew (a
leaked one) stops being trusted within that time. When the provider is down, the cached keys keep serving; with
none yet, requests answer `503 identity_unavailable`, not 401, since the caller did nothing wrong. A failed
fetch is logged as a warning, at most once per `WARN_EVERY`.

Verifying an RS256 signature costs about 0.1 ms of CPU, and a browser sends the same token with every request
for its 5 minutes. Accepted tokens are therefore remembered (by their SHA-256, never the token) for at most
`REMEMBER` and never past their `exp`, up to `REMEMBERED` tokens; a change of the key set forgets them all.
Refused tokens are not remembered.

The token's `name` is there only when the web app asked for it (the `profile` scope). It is personal data: used to
show the user their own name (`GET /v1/me`), never logged, and never a reason to refuse a token.

Every refusal is `401 unauthenticated` with `WWW-Authenticate: Bearer error="invalid_token"`. Why it was
refused goes to the request's span (`auth.reason`), never to the response, and the token is never logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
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
MAX_KEY_AGE = 600.0  # seconds before cached keys are refreshed in the background (withdrawn keys drop out)
REMEMBER = 60.0  # seconds an accepted token is remembered, at most (and never past its exp)
REMEMBERED = 20_000  # accepted tokens remembered per process (about 300 B each)
WARN_EVERY = 60.0  # seconds between warnings about failed JWKS fetches
MAX_NAME = 255  # characters; a longer display name is ignored
MAX_TOKEN = 8 * 1024  # bytes; a Keycloak access token is about 1.5 KiB
TENANT_CLAIM = "tenant_organizations"
INVALID_TOKEN = 'Bearer error="invalid_token"'  # noqa: S105 - an RFC 6750 challenge, not a secret

logger = logging.getLogger("horizon.access_tokens")


@dataclass(frozen=True, slots=True)
class Caller:
    """What a verified token says about its bearer."""

    tenant: TenantContext
    user_id: str
    roles: frozenset[str]
    display_name: str | None = field(default=None, repr=False)  # personal data: kept out of logs and traces
    # Until when the token is accepted (epoch, with the leeway): for what outlives a request, such as a socket.
    accepted_until: float = field(default=0.0, compare=False)


class TokenRejected(Exception):
    """A token that is not accepted; `reason` is for the span only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TokenVerifier[C]:
    """Verifies access tokens of one issuer for one audience, with the issuer's keys cached in memory. A subclass says
    who the caller of a verified token is (`_caller`)."""

    def __init__(self, *, issuer: str, audience: str, http: httpx.AsyncClient, jwks_url: str | None = None) -> None:
        self.issuer = issuer
        self.audience = audience
        self._http = http
        self._jwks_url = jwks_url
        self._keys: dict[str, PyJWK] = {}
        self._fetched_at: float | None = None  # monotonic time of the last fetch attempt
        self._loaded_at: float | None = None  # monotonic time of the last successful fetch
        self._refreshing: asyncio.Task[None] | None = None
        self._remembered: OrderedDict[bytes, tuple[C, float]] = OrderedDict()  # digest → caller, until (epoch)
        self._warned_at: float | None = None

    async def verify(self, authorization: str | None) -> C:
        """The caller of a request with this `Authorization` header. `Unauthenticated` unless it carries an
        acceptable Bearer token; `IdentityUnavailable` when no key could ever be fetched."""
        span = trace.get_current_span()
        try:
            caller = await self._verify(authorization)
        except TokenRejected as rejected:
            span.set_attribute("auth.outcome", "rejected")
            span.set_attribute("auth.reason", rejected.reason)
            raise Unauthenticated("a valid access token is required", challenge=INVALID_TOKEN) from None
        span.set_attribute("auth.outcome", "accepted")
        return caller

    async def _verify(self, authorization: str | None) -> C:
        if authorization is None:
            raise TokenRejected("missing")
        scheme, _, token = authorization.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise TokenRejected("not_bearer")
        if len(token) > MAX_TOKEN:
            raise TokenRejected("too_large")
        self._refresh_if_stale()
        digest = hashlib.sha256(token.encode()).digest()
        remembered = self._remembered.get(digest)
        if remembered is not None:
            caller, until = remembered
            if time.time() < until:
                self._remembered.move_to_end(digest)
                return caller
            del self._remembered[digest]
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError:
            raise TokenRejected("malformed") from None
        if header.get("alg") not in ALGORITHMS:
            raise TokenRejected("algorithm")
        kid = header.get("kid")
        if not isinstance(kid, str):
            raise TokenRejected("no_key_id")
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
            raise TokenRejected("expired") from None
        except jwt.InvalidAudienceError:
            raise TokenRejected("audience") from None
        except jwt.InvalidIssuerError:
            raise TokenRejected("issuer") from None
        except jwt.InvalidTokenError:
            raise TokenRejected("invalid") from None
        if claims.get("typ") != "Bearer":
            raise TokenRejected("not_an_access_token")
        caller = self._caller(claims)
        self._remember(digest, caller, float(claims["exp"]))
        return caller

    def _caller(self, claims: Mapping[str, Any]) -> C:
        """The caller the verified `claims` name; `TokenRejected` when they name none."""
        raise NotImplementedError

    def _remember(self, digest: bytes, caller: C, expires: float) -> None:
        self._remembered[digest] = (caller, min(expires, time.time() + REMEMBER))
        if len(self._remembered) > REMEMBERED:
            self._remembered.popitem(last=False)  # the least recently used

    def _refresh_if_stale(self) -> None:
        """Start a background refresh when the keys are older than MAX_KEY_AGE; requests do not wait for it."""
        now = time.monotonic()
        if self._loaded_at is None or now - self._loaded_at < MAX_KEY_AGE:
            return
        if self._fetched_at is not None and now - self._fetched_at < REFRESH_EVERY:
            return  # a fetch just ran (and failed, or is running): do not retry on every request
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.create_task(self._fetch())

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
        raise TokenRejected("unknown_key")

    async def refresh(self) -> None:
        """Fetch the issuer's keys once for every caller waiting on them. A failure keeps the cached keys."""
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.create_task(self._fetch())
        # Shielded: a request that gives up does not cancel the fetch the others wait for.
        await asyncio.shield(self._refreshing)

    async def _fetch(self) -> None:
        self._fetched_at = time.monotonic()
        try:
            keys = await self._download()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError) as exc:
            self._warn(type(exc).__name__)
            return
        if not keys:
            self._warn("no_signing_keys")
            return
        if keys.keys() != self._keys.keys():
            self._remembered.clear()  # a withdrawn key must not live on through remembered tokens
        self._keys = keys
        self._loaded_at = time.monotonic()

    async def _download(self) -> dict[str, PyJWK]:
        if self._jwks_url is None:
            discovery = (await self._http.get(f"{self.issuer}/.well-known/openid-configuration")).raise_for_status()
            metadata = discovery.json()
            if metadata["issuer"] != self.issuer:  # OIDC Discovery §4.3: the document must name this issuer
                raise ValueError("the discovery document names another issuer")
            jwks_url = str(metadata["jwks_uri"])
            if self.issuer.startswith("https://") and not jwks_url.startswith("https://"):
                raise ValueError("the JWKS of an https issuer must be fetched over https")
            self._jwks_url = jwks_url
        document = (await self._http.get(self._jwks_url)).raise_for_status().json()
        keys: dict[str, PyJWK] = {}
        for entry in document["keys"]:
            if not isinstance(entry, dict) or entry.get("use", "sig") != "sig":
                continue  # encryption keys
            if entry.get("alg", "RS256") not in ALGORITHMS or not isinstance(entry.get("kid"), str):
                continue
            try:
                keys[entry["kid"]] = PyJWK(entry)
            except jwt.PyJWKError:
                continue
        return keys

    def _warn(self, reason: str) -> None:
        trace.get_current_span().set_attribute("auth.jwks_error", reason)
        now = time.monotonic()
        if self._warned_at is None or now - self._warned_at >= WARN_EVERY:
            self._warned_at = now
            logger.warning(
                "identity provider keys not fetched",
                extra={"reason": reason, "keys_cached": len(self._keys)},
            )

    @property
    def has_keys(self) -> bool:
        return bool(self._keys)


class AccessTokenVerifier(TokenVerifier[Caller]):
    """Verifies the tokens of the customers' realm: their caller acts for one tenant."""

    def _caller(self, claims: Mapping[str, Any]) -> Caller:
        return Caller(
            _tenant(claims),
            token_subject(claims),
            self._roles(claims),
            _display_name(claims),
            accepted_until=float(claims["exp"]) + LEEWAY,
        )


def token_subject(claims: Mapping[str, Any]) -> str:
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > 255:
        raise TokenRejected("subject")
    return subject


def _display_name(claims: Mapping[str, Any]) -> str | None:
    """The user's name; None when the token carries none, or something that is not a name."""
    name = claims.get("name")
    if not isinstance(name, str):
        return None
    name = name.strip()
    return name if 0 < len(name) <= MAX_NAME else None


def _tenant(claims: Mapping[str, Any]) -> TenantContext:
    """The tenant of the token's single organization (ADR-0016: the only source of a request's tenant)."""
    organizations = claims.get(TENANT_CLAIM)
    if not isinstance(organizations, dict) or len(organizations) != 1:
        raise TokenRejected("organizations")  # none, several, or not the mapper's shape
    ((alias, attributes),) = organizations.items()
    # A tenant's connection has its organization's alias (ADR-0032): another tenant's provider never signs in here.
    if claims.get("idp") not in (None, alias):
        raise TokenRejected("identity_provider")
    values = attributes.get("tenant_id") if isinstance(attributes, dict) else None
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
        raise TokenRejected("tenant")
    try:
        return TenantContext(uuid.UUID(values[0]))
    except ValueError:
        raise TokenRejected("tenant") from None
