"""Access token verification, with keys made here and a JWKS served in memory: no network."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import time
import uuid
from collections.abc import Callable
from hashlib import sha256
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from horizon.core.http import access_tokens
from horizon.core.http.access_tokens import REFRESH_EVERY, AccessTokenVerifier, Caller
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import IdentityUnavailable, Unauthenticated
from horizon.core.http.identity import Identity
from horizon.core.http.problems import install_problem_handlers
from horizon.core.tenancy import current_tenant

ISSUER = "https://id.example.test/realms/horizon"
AUDIENCE = "horizon-api"
TENANT = uuid.UUID("0b9e6c8a-3f4e-4d0c-9a51-7f3a2e1c5d10")


class Provider:
    """An identity provider: signing keys, a JWKS endpoint that counts its fetches, and an outage switch."""

    def __init__(self) -> None:
        self.keys: dict[str, rsa.RSAPrivateKey] = {}
        self.fetches = 0
        self.down = False
        self.discovery: dict[str, Any] = {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/protocol/openid-connect/certs"}
        self.jwks_override: Any = None
        self.rotate()

    def rotate(self) -> str:
        kid = f"k{len(self.keys) + 1}"
        self.keys[kid] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.current = kid
        return kid

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json=self.discovery)
        self.fetches += 1
        if self.jwks_override is not None:
            return httpx.Response(200, json=self.jwks_override)
        keys = [
            {**json.loads(RSAAlgorithm.to_jwk(key.public_key())), "kid": kid, "use": "sig", "alg": "RS256"}
            for kid, key in self.keys.items()
        ]
        return httpx.Response(200, json={"keys": keys})

    def token(self, *, kid: str | None = None, headers: dict[str, Any] | None = None, **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "4f1c2d3e-user",
            "typ": "Bearer",
            "iat": now,
            "exp": now + 300,
            "tenant_organizations": {"acme": {"tenant_id": [str(TENANT)]}},
            "resource_access": {AUDIENCE: {"roles": ["viewer", "demand-planner"]}, "other": {"roles": ["x"]}},
        }
        claims.update(overrides)
        claims = {name: value for name, value in claims.items() if value is not None}
        kid = kid or self.current
        return jwt.encode(claims, self.keys[kid], algorithm="RS256", headers={"kid": kid, **(headers or {})})

    def public_pem(self) -> bytes:
        return (
            self.keys[self.current]
            .public_key()
            .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        )


def verify_with(provider: Provider, *headers: str | None) -> list[Caller | Exception]:
    """Verify each Authorization header with one verifier, in one event loop."""

    async def scenario() -> list[Caller | Exception]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)) as http:
            verifier = AccessTokenVerifier(issuer=ISSUER, audience=AUDIENCE, http=http)
            outcomes: list[Caller | Exception] = []
            for header in headers:
                try:
                    outcomes.append(await verifier.verify(header))
                except (Unauthenticated, IdentityUnavailable) as exc:
                    outcomes.append(exc)
            return outcomes

    return asyncio.run(scenario())


def bearer(token: str) -> str:
    return f"Bearer {token}"


def test_a_valid_token_names_the_tenant_user_and_api_roles() -> None:
    provider = Provider()

    (caller,) = verify_with(provider, bearer(provider.token()))

    assert caller == Caller(
        tenant=caller.tenant, user_id="4f1c2d3e-user", roles=frozenset({"viewer", "demand-planner"})
    )  # type: ignore[union-attr]
    assert caller.tenant.tenant_id == TENANT  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("claim", "expected"),
    [
        ("Ana Souza", "Ana Souza"),
        ("  Ana Souza ", "Ana Souza"),
        (None, None),  # not asked for: the token was issued without the profile scope
        ("   ", None),
        (["Ana"], None),
        ("x" * (access_tokens.MAX_NAME + 1), None),
    ],
)
def test_the_name_is_optional_and_never_refuses_a_token(claim: object, expected: str | None) -> None:
    provider = Provider()

    (caller,) = verify_with(provider, bearer(provider.token(name=claim)))

    assert isinstance(caller, Caller) and caller.display_name == expected
    assert "Ana" not in repr(caller)  # personal data stays out of logs


def _unsigned(claims: dict[str, Any], header: dict[str, Any]) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part(header)}.{part(claims)}."


def _hs256_with_public_key(provider: Provider) -> str:
    """The algorithm confusion attack: HS256 keyed with the RSA public key, which anyone can download."""
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "typ": "Bearer", "iat": now, "exp": now + 300}
    header = {"alg": "HS256", "typ": "JWT", "kid": provider.current}

    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    signing_input = f"{part(header)}.{part(claims)}"
    signature = hmac.new(provider.public_pem(), signing_input.encode(), sha256).digest()
    return f"{signing_input}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}"


REFUSED: dict[str, Callable[[Provider], str | None]] = {
    "no header": lambda p: None,
    "another scheme": lambda p: f"Basic {p.token()}",
    "empty bearer": lambda p: "Bearer ",
    "not a jwt": lambda p: "Bearer not.a.jwt",
    "too large": lambda p: bearer("a" * 9000),
    "expired": lambda p: bearer(p.token(iat=int(time.time()) - 900, exp=int(time.time()) - 60)),
    "not yet valid": lambda p: bearer(p.token(nbf=int(time.time()) + 600)),
    "issued in the future": lambda p: bearer(p.token(iat=int(time.time()) + 600)),
    "another issuer": lambda p: bearer(p.token(iss="https://evil.example.test/realms/horizon")),
    "another audience": lambda p: bearer(p.token(aud="account")),
    "no audience": lambda p: bearer(p.token(aud=None)),
    "no expiry": lambda p: bearer(p.token(exp=None)),
    "no subject": lambda p: bearer(p.token(sub=None)),
    "an id token": lambda p: bearer(p.token(typ="ID")),
    "a refresh token": lambda p: bearer(p.token(typ="Refresh")),
    "alg none": lambda p: bearer(
        _unsigned({"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "typ": "Bearer"}, {"alg": "none", "kid": p.current})
    ),
    "hs256 with the public key": lambda p: bearer(_hs256_with_public_key(p)),
    "no key id": lambda p: bearer(
        jwt.encode({"sub": "x"}, p.keys[p.current], algorithm="RS256")  # no kid header
    ),
    "a key the provider does not have": lambda p: bearer(
        jwt.encode(
            {
                "iss": ISSUER,
                "aud": AUDIENCE,
                "sub": "x",
                "typ": "Bearer",
                "iat": int(time.time()),
                "exp": int(time.time()) + 60,
            },
            rsa.generate_private_key(public_exponent=65537, key_size=2048),
            algorithm="RS256",
            headers={"kid": p.current},  # a real key id, another key: the signature fails
        )
    ),
    "no organization": lambda p: bearer(p.token(tenant_organizations=None)),
    "two organizations": lambda p: bearer(
        p.token(tenant_organizations={"a": {"tenant_id": [str(TENANT)]}, "b": {"tenant_id": [str(uuid.uuid4())]}})
    ),
    "the scope's alias list": lambda p: bearer(p.token(tenant_organizations=["acme"])),
    "organization without tenant": lambda p: bearer(p.token(tenant_organizations={"acme": {}})),
    "two tenant ids": lambda p: bearer(
        p.token(tenant_organizations={"acme": {"tenant_id": [str(TENANT), str(uuid.uuid4())]}})
    ),
    "tenant not a uuid": lambda p: bearer(p.token(tenant_organizations={"acme": {"tenant_id": ["acme"]}})),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_a_token_that_is_not_acceptable_is_refused(case: str) -> None:
    provider = Provider()

    (outcome,) = verify_with(provider, REFUSED[case](provider))

    assert isinstance(outcome, Unauthenticated), outcome
    assert outcome.challenge == 'Bearer error="invalid_token"'


def test_a_token_of_another_organizations_provider_is_refused() -> None:
    """A tenant's connection to its own identity provider has its organization's alias (ADR-0032)."""
    provider = Provider()

    own, other, odd = verify_with(
        provider,
        bearer(provider.token(idp="acme")),
        bearer(provider.token(idp="globex")),
        bearer(provider.token(idp=["acme"])),
    )

    assert isinstance(own, Caller) and own.tenant.tenant_id == TENANT
    assert isinstance(other, Unauthenticated) and isinstance(odd, Unauthenticated)


def test_roles_of_other_clients_and_malformed_roles_are_ignored() -> None:
    provider = Provider()
    token = provider.token(resource_access={AUDIENCE: {"roles": ["viewer", 7, None]}, "account": {"roles": ["admin"]}})

    (caller,) = verify_with(provider, bearer(token))

    assert caller.roles == frozenset({"viewer"})  # type: ignore[union-attr]


def test_a_token_without_roles_has_none() -> None:
    provider = Provider()

    (caller,) = verify_with(provider, bearer(provider.token(resource_access=None)))

    assert caller.roles == frozenset()  # type: ignore[union-attr]


def test_a_rotated_key_is_fetched_once() -> None:
    provider = Provider()
    old = provider.token()

    async def scenario() -> tuple[list[Caller], int]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)) as http:
            verifier = AccessTokenVerifier(issuer=ISSUER, audience=AUDIENCE, http=http)
            await verifier.verify(bearer(old))
            verifier._fetched_at = time.monotonic() - REFRESH_EVERY  # the last fetch is old enough to repeat
            provider.rotate()
            new = provider.token()
            callers = await asyncio.gather(*(verifier.verify(bearer(new)) for _ in range(50)))
            callers.append(await verifier.verify(bearer(old)))  # the old key is still published
            return callers, provider.fetches

    callers, fetches = asyncio.run(scenario())
    assert all(caller.tenant.tenant_id == TENANT for caller in callers)
    assert fetches == 2  # at start, then once for the 50 requests with the new key


def test_made_up_key_ids_do_not_flood_the_provider() -> None:
    provider = Provider()
    forged = [bearer(provider.token(headers={"kid": f"forged-{n}"})) for n in range(200)]

    outcomes = verify_with(provider, bearer(provider.token()), *forged)

    assert all(isinstance(outcome, Unauthenticated) for outcome in outcomes[1:])
    assert provider.fetches == 1  # the first fetch is recent: unknown ids do not trigger another


def test_cached_keys_keep_serving_while_the_provider_is_down() -> None:
    provider = Provider()

    async def scenario() -> Caller:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)) as http:
            verifier = AccessTokenVerifier(issuer=ISSUER, audience=AUDIENCE, http=http)
            await verifier.refresh()
            provider.down = True
            verifier._fetched_at = time.monotonic() - REFRESH_EVERY
            await verifier.refresh()  # fails: the cached keys stay
            return await verifier.verify(bearer(provider.token()))

    assert asyncio.run(scenario()).tenant.tenant_id == TENANT


def test_without_any_key_the_identity_provider_is_unavailable() -> None:
    provider = Provider()
    provider.down = True

    (outcome,) = verify_with(provider, bearer(provider.token()))

    assert isinstance(outcome, IdentityUnavailable)


def _app(provider: Provider, http: httpx.AsyncClient) -> Any:
    from fastapi import FastAPI

    app = FastAPI()
    install_problem_handlers(app)
    app.state.token_verifier = AccessTokenVerifier(issuer=ISSUER, audience=AUDIENCE, http=http)
    app.state.rate_limiter = None
    router = api_router()

    @router.get("/whoami")
    async def whoami(identity: Identity) -> dict[str, object]:
        bound = current_tenant()
        return {
            "tenant": str(identity.tenant.tenant_id),
            "bound": str(bound.tenant_id) if bound else None,
            "roles": sorted(identity.roles),
        }

    app.include_router(router)
    return app


def test_the_api_binds_the_tenant_of_the_token() -> None:
    provider = Provider()

    async def scenario() -> list[httpx.Response]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)) as http:
            app = _app(provider, http)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                spoofed = {"X-Tenant-Id": str(uuid.uuid4())}  # nothing but the token sets the tenant
                return [
                    await client.get("/v1/whoami", headers={"Authorization": bearer(provider.token()), **spoofed}),
                    await client.get("/v1/whoami", headers={"Authorization": bearer(provider.token(typ="ID"))}),
                    await client.get("/v1/whoami"),
                ]

    accepted, wrong_type, anonymous = asyncio.run(scenario())
    assert accepted.json() == {"tenant": str(TENANT), "bound": str(TENANT), "roles": ["demand-planner", "viewer"]}
    assert (wrong_type.status_code, wrong_type.headers["www-authenticate"]) == (401, 'Bearer error="invalid_token"')
    assert wrong_type.json()["code"] == "unauthenticated"
    assert wrong_type.json()["detail"] == "a valid access token is required"  # the reason stays in the span
    assert (anonymous.status_code, anonymous.json()["code"]) == (401, "unauthenticated")


def test_the_api_answers_503_when_no_key_could_be_fetched() -> None:
    provider = Provider()
    provider.down = True

    async def scenario() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)) as http:
            transport = httpx.ASGITransport(app=_app(provider, http))
            async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
                return await client.get("/v1/whoami", headers={"Authorization": bearer(provider.token())})

    response = asyncio.run(scenario())
    assert (response.status_code, response.json()["code"]) == (503, "identity_unavailable")


def _run_with(provider: Provider, scenario: Callable[[AccessTokenVerifier], Any]) -> Any:
    async def run() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider.handler)) as http:
            return await scenario(AccessTokenVerifier(issuer=ISSUER, audience=AUDIENCE, http=http))

    return asyncio.run(run())


def test_a_withdrawn_key_stops_being_trusted() -> None:
    provider = Provider()
    leaked = provider.current
    token = bearer(provider.token())

    async def scenario(verifier: AccessTokenVerifier) -> object:
        await verifier.verify(token)  # trusted, and remembered
        provider.rotate()
        del provider.keys[leaked]  # the provider withdraws the leaked key
        verifier._loaded_at = time.monotonic() - access_tokens.MAX_KEY_AGE
        verifier._fetched_at = time.monotonic() - access_tokens.REFRESH_EVERY
        await verifier.verify(bearer(provider.token()))  # starts the background refresh, does not wait for it
        assert verifier._refreshing is not None
        await verifier._refreshing
        try:
            return await verifier.verify(token)
        except Unauthenticated as exc:
            return exc

    assert isinstance(_run_with(provider, scenario), Unauthenticated)


def test_an_accepted_token_is_verified_once(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Provider()
    token = bearer(provider.token())
    decoded: list[str] = []
    real_decode = jwt.decode

    def counting_decode(*args: Any, **kwargs: Any) -> Any:
        decoded.append("x")
        return real_decode(*args, **kwargs)

    monkeypatch.setattr(access_tokens.jwt, "decode", counting_decode)

    callers = verify_with(provider, *[token] * 100)

    assert len({id(caller) for caller in callers}) == 1 and isinstance(callers[0], Caller)
    assert len(decoded) == 1


def test_a_remembered_token_is_forgotten_at_its_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Provider()
    token = bearer(provider.token(exp=int(time.time()) + 2))
    decoded: list[str] = []
    real_decode = jwt.decode

    def counting_decode(*args: Any, **kwargs: Any) -> Any:
        decoded.append("x")
        return real_decode(*args, **kwargs)

    monkeypatch.setattr(access_tokens.jwt, "decode", counting_decode)

    async def scenario(verifier: AccessTokenVerifier) -> None:
        await verifier.verify(token)
        await verifier.verify(token)  # remembered
        later = time.time() + 5
        monkeypatch.setattr(access_tokens.time, "time", lambda: later)  # past its exp: verified again
        await verifier.verify(token)

    _run_with(provider, scenario)
    assert len(decoded) == 2


def test_remembered_tokens_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Provider()
    monkeypatch.setattr(access_tokens, "REMEMBERED", 3)

    async def scenario(verifier: AccessTokenVerifier) -> int:
        for n in range(10):
            await verifier.verify(bearer(provider.token(sub=f"user-{n}")))
        return len(verifier._remembered)

    assert _run_with(provider, scenario) == 3


@pytest.mark.parametrize(
    "fault",
    ["another issuer", "a plain http jwks", "a list", "no keys member", "keys of another shape", "no signing key"],
)
def test_a_bad_key_document_is_unavailable_not_a_fault(fault: str, caplog: pytest.LogCaptureFixture) -> None:
    provider = Provider()
    https_issuer = {"issuer": ISSUER}
    provider.discovery = {
        "another issuer": {**https_issuer, "issuer": "https://other.example.test/realms/horizon", "jwks_uri": "x"},
        "a plain http jwks": {**https_issuer, "jwks_uri": "http://id.example.test/certs"},
    }.get(fault, provider.discovery)
    provider.jwks_override = {
        "a list": [1, 2],
        "no keys member": {"other": []},
        "keys of another shape": {"keys": ["k", 3, None]},
        "no signing key": {"keys": [{"kid": "e1", "kty": "RSA", "use": "enc", "n": "AQAB", "e": "AQAB"}]},
    }.get(fault)

    outcomes = verify_with(provider, *[bearer(provider.token())] * 3)

    assert all(isinstance(outcome, IdentityUnavailable) for outcome in outcomes)
    warnings = [record for record in caplog.records if record.name == "horizon.access_tokens"]
    assert len(warnings) == 1  # rate-limited, however many requests fail
