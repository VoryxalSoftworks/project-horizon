"""Who gets into the admin console (issue #114, ADR-0031): tokens made here, a JWKS served in memory, no network."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.routing import APIRoute, iter_route_contexts
from jwt.algorithms import RSAAlgorithm

from horizon.core.auditing import audited_actions
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.conventions import calls
from horizon.core.http.errors import Unauthenticated, declared_errors
from horizon.core.settings import load_settings
from horizon_console.app import create_app
from horizon_console.identity import PLATFORM_ADMIN, PlatformTokenVerifier, platform_admin

CUSTOMERS, PLATFORM = "https://id.example.test/realms/horizon", "https://id.example.test/realms/horizon-platform"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # of both realms: only the claims tell them apart
ROUTES = [
    ("GET", "/console/v1/tenants"),
    ("GET", f"/console/v1/tenants/{uuid.uuid4()}"),
    ("PUT", f"/console/v1/tenants/{uuid.uuid4()}/plan"),
]


def keys(_: httpx.Request) -> httpx.Response:
    jwk = {**json.loads(RSAAlgorithm.to_jwk(KEY.public_key())), "kid": "k1", "use": "sig", "alg": "RS256"}
    return httpx.Response(200, json={"keys": [jwk]})


def token(**changes: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": PLATFORM,
        "aud": "horizon-console",
        "azp": "horizon-console-web",
        "sub": "a-person",
        "typ": "Bearer",
        "iat": now,
        "exp": now + 270,
        "resource_access": {"horizon-console": {"roles": [PLATFORM_ADMIN]}},
        **changes,
    }
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "k1"})


def customer_token() -> str:
    return token(
        iss=CUSTOMERS,
        aud="horizon-api",
        azp="horizon-web",
        tenant_organizations={"acme": {"tenant_id": [str(uuid.uuid4())]}},
        resource_access={"horizon-api": {"roles": ["tenant-admin", PLATFORM_ADMIN]}},
    )


def ask(headers: dict[str, str], routes: list[tuple[str, str]] = ROUTES) -> list[tuple[int, str]]:
    """Status and code of each route, on a console without a database: a request let in would fail with 500."""

    async def scenario() -> list[tuple[int, str]]:
        app = create_app(load_settings())
        async with httpx.AsyncClient(transport=httpx.MockTransport(keys)) as identity:
            app.state.token_verifier = PlatformTokenVerifier(
                issuer=PLATFORM,
                audience="horizon-console",
                client_id="horizon-console-web",
                jwks_url=f"{PLATFORM}/certs",
                http=identity,
            )
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://console") as http:
                answers = [await http.request(method, path, headers=headers) for method, path in routes]
        return [(answer.status_code, answer.json().get("code", "")) for answer in answers]

    return asyncio.run(scenario())


def refused(value: str) -> bool:
    return ask({"Authorization": f"Bearer {value}"}) == [(401, "unauthenticated")] * len(ROUTES)


def test_a_customer_token_is_refused() -> None:
    assert refused(customer_token())


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": CUSTOMERS},
        {"aud": "horizon-api"},
        {"azp": "admin-cli"},  # a built-in client of the realm
        {"azp": None},
        {"typ": "ID"},
        {"exp": int(time.time()) - 3600},
    ],
)
def test_one_wrong_claim_is_enough_to_be_refused(changes: dict[str, Any]) -> None:
    assert refused(token(**changes))


def test_a_platform_token_is_refused_by_the_api() -> None:
    async def scenario() -> frozenset[str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(keys)) as http:
            api = AccessTokenVerifier(
                issuer=CUSTOMERS, audience="horizon-api", http=http, jwks_url=f"{CUSTOMERS}/certs"
            )
            accepted = await api.verify(f"Bearer {customer_token()}")  # the API knows the key: only the realm differs
            with pytest.raises(Unauthenticated):
                await api.verify(f"Bearer {token()}")
            return accepted.roles

    assert "tenant-admin" in asyncio.run(scenario())


@pytest.mark.parametrize(
    "access", [{}, {"horizon-console": {"roles": ["viewer"]}}, {"other": {"roles": [PLATFORM_ADMIN]}}]
)
def test_a_platform_user_without_the_role_is_refused(access: dict[str, Any]) -> None:
    answers = ask({"Authorization": f"Bearer {token(resource_access=access)}"})

    assert answers == [(403, "forbidden")] * len(ROUTES)


def test_a_platform_admin_gets_in() -> None:
    # past the door there is no database here
    assert ask({"Authorization": f"Bearer {token()}"}, ROUTES[:1]) == [(500, "internal_error")]


def test_the_development_identity_and_api_keys_do_not_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_DEV_TENANT", str(uuid.uuid4()))

    assert ask({}) == [(401, "unauthenticated")] * len(ROUTES)
    assert refused("hzk_0123456789")


def test_a_console_without_an_issuer_lets_nobody_in() -> None:
    async def scenario() -> int:
        transport = httpx.ASGITransport(app=create_app(load_settings()))
        async with httpx.AsyncClient(transport=transport, base_url="http://console") as http:
            answer = await http.get("/console/v1/tenants", headers={"Authorization": f"Bearer {token()}"})
            return answer.status_code

    assert asyncio.run(scenario()) == 401


def test_every_route_asks_for_a_platform_admin_and_declares_its_errors_and_audit() -> None:
    """A route added later without one of these fails here, as the API's own checks do for `/v1`."""
    probes = {"/healthz", "/readyz"}
    found = {}
    for route in iter_route_contexts(create_app(load_settings()).routes):
        if route.path in probes:
            continue
        original = route.original_route
        assert isinstance(original, APIRoute), route.path
        assert str(route.path).startswith("/console/v1/")
        assert platform_admin in set(calls(route.dependant)), route.path
        assert declared_errors(original.endpoint) is not None, route.path
        for method in route.methods or ():
            found[(method, str(route.path))] = audited_actions(original.endpoint)
    assert [route for route, actions in found.items() if route[0] != "GET" and actions is None] == []
    assert found[("PUT", "/console/v1/tenants/{tenant_id}/plan")] == ("subscription.changed",)
