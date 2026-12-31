"""The doors between a supplier's person and the product (issue #145, ADR-0036): with a token of the suppliers' realm
that is valid in every other way, every route of the product, and with everybody else's credentials every route of the
portal. Tokens are made here and the keys served in memory: no network, no database."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
import yaml
from agent_certs import TestCA
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from horizon.core.auditing import audited_actions
from horizon.core.database import create_database_engine
from horizon.core.db_roles import CONSOLE, INGEST
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.contract import contract_violations
from horizon.core.http.conventions import calls
from horizon.core.http.errors import declared_errors
from horizon.core.http.live import EVENTS, Close
from horizon.core.http.pagination import encode_cursor, query_digest
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints import api as product
from horizon_console import app as console
from horizon_console.identity import PLATFORM_ADMIN, PlatformTokenVerifier
from horizon_gateway import app as gateway
from horizon_portal import app as portal
from horizon_portal import openapi
from horizon_portal.identity import SupplierTokenVerifier, person
from horizon_portal.routes import PREFIX

REALMS = ("horizon", "horizon-platform", "horizon-suppliers")
ISSUERS = {name: f"https://id.example.test/realms/{name}" for name in REALMS}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # of every realm: only the claims tell them apart
# What answers everybody, and says nothing of anybody.
OPEN = {"/healthz", "/readyz", "/version", "/openapi.json"}
API = Path(__file__).resolve().parents[3] / "api"


def keys(_: httpx.Request) -> httpx.Response:
    jwk = {**json.loads(RSAAlgorithm.to_jwk(KEY.public_key())), "kid": "k1", "use": "sig", "alg": "RS256"}
    return httpx.Response(200, json={"keys": [jwk]})


def signed(**claims: Any) -> str:
    now = int(time.time())
    every = {"sub": str(uuid.uuid4()), "typ": "Bearer", "iat": now, "exp": now + 270, **claims}
    return jwt.encode(every, KEY, algorithm="RS256", headers={"kid": "k1"})


def supplier_token(**changes: Any) -> str:
    """With all that the other doors look for, so that only the realm is wrong for them."""
    claims = {
        "iss": ISSUERS["horizon-suppliers"],
        "aud": ["horizon-portal", "horizon-api", "horizon-console"],
        "azp": "horizon-portal-web",
        "tenant_organizations": {"acme": {"tenant_id": [str(uuid.uuid4())]}},
        "resource_access": {
            "horizon-api": {"roles": ["tenant-admin"]},
            "horizon-console": {"roles": [PLATFORM_ADMIN]},
        },
    }
    return signed(**claims | changes)


@asynccontextmanager
async def door(app: FastAPI, kind: type, issuer: str, audience: str, **more: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(keys)) as identity:
        app.state.token_verifier = kind(
            issuer=ISSUERS[issuer], audience=audience, jwks_url=f"{ISSUERS[issuer]}/certs", http=identity, **more
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://door") as http:
            yield http


def the_portal() -> Any:  # noqa: ANN401 - a context manager
    app = portal.create_app(load_settings())
    return door(app, SupplierTokenVerifier, "horizon-suppliers", "horizon-portal", client_id="horizon-portal-web")


async def walk(app: FastAPI, http: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, tuple[int, str]]:
    """The status and code of every route of the app, open ones left out."""
    found = {}
    for context in iter_route_contexts(app.routes):
        if context.path in OPEN:
            continue
        path = re.sub(r"\{\w+(:\w+)?\}", str(uuid.uuid4()), str(context.path))
        for method in sorted((context.methods or set()) - {"HEAD", "OPTIONS"}):
            answer = await http.request(method, path, headers=headers, **({} if method == "GET" else {"json": {}}))
            found[f"{method} {context.path}"] = (answer.status_code, str(answer.json().get("code", "")))
    return found


def test_every_route_of_the_product_refuses_a_supplier() -> None:
    """A route added later is walked too, by itself."""
    headers = {"Authorization": f"Bearer {supplier_token()}"}

    async def scenario() -> dict[str, dict[str, tuple[int, str]]]:
        api = product.create_app(load_settings())
        api.state.rate_limiter = None
        inside = console.create_app(load_settings(local_database_role=CONSOLE))
        settings = load_settings(local_database_role=INGEST).model_copy(update={"gateway_agent_ca": TestCA.new().pem})
        agents = gateway.create_app(settings)
        # Never reached: a route looks for them before it looks at the certificate.
        agents.state.unit_of_work = UnitOfWork(create_database_engine(settings))
        agents.state.object_storage = ObjectStorage.from_settings(settings)
        client = {"client_id": "horizon-console-web"}
        async with door(api, AccessTokenVerifier, "horizon", "horizon-api") as http:
            found = {"api": await walk(api, http, headers)}
        async with door(inside, PlatformTokenVerifier, "horizon-platform", "horizon-console", **client) as http:
            found["console"] = await walk(inside, http, headers)
        transport = httpx.ASGITransport(app=agents, raise_app_exceptions=False)  # it takes certificates, never a token
        async with httpx.AsyncClient(transport=transport, base_url="http://door") as http:
            found["gateway"] = await walk(agents, http, headers)
        return found

    found = asyncio.run(scenario())
    assert (len(found["api"]) > 150, len(found["console"]) > 10, len(found["gateway"]) > 5) == (True, True, True)
    let_in = [(name, route, answer) for name in found for route, answer in found[name].items() if answer[0] != 401]
    assert let_in == []


def test_the_live_socket_refuses_a_supplier() -> None:
    app = product.create_app(load_settings())
    with TestClient(app) as client:  # with its lifespan: a socket needs the hub
        client.app.state.token_verifier = AccessTokenVerifier(  # type: ignore[attr-defined]
            issuer=ISSUERS["horizon"],
            audience="horizon-api",
            jwks_url=f"{ISSUERS['horizon']}/certs",
            http=httpx.AsyncClient(transport=httpx.MockTransport(keys)),
        )
        with client.websocket_connect(EVENTS) as socket:
            socket.send_json({"type": "authenticate", "token": supplier_token()})
            closed = socket.receive()
    assert (closed["type"], closed["code"]) == ("websocket.close", Close.EXPIRED)


CUSTOMER = {"iss": ISSUERS["horizon"], "azp": "horizon-web"}
PLATFORM = {"iss": ISSUERS["horizon-platform"], "azp": "horizon-console-web"}


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "Bearer hzk_0123456789",  # an API key's prefix
        f"Bearer {supplier_token(**CUSTOMER)}",
        f"Bearer {supplier_token(**PLATFORM)}",
        f"Bearer {supplier_token(azp='account-console')}",  # a built-in client of the realm
        f"Bearer {supplier_token(azp=None)}",
        f"Bearer {supplier_token(azp='horizon-supplier-accounts')}",
        f"Bearer {supplier_token(aud='horizon-api')}",
        f"Bearer {supplier_token(typ='ID')}",
        f"Bearer {supplier_token(exp=int(time.time()) - 3600)}",
    ],
    ids=["none", "key", "customer", "platform", "client", "no client", "service", "audience", "id token", "expired"],
)
def test_the_portal_refuses_everybody_else(monkeypatch: pytest.MonkeyPatch, authorization: str | None) -> None:
    monkeypatch.setenv("HORIZON_DEV_TENANT", str(uuid.uuid4()))  # the API's development identity is none here

    async def scenario() -> dict[str, tuple[int, str]]:
        async with the_portal() as http:
            app = http._transport.app
            return await walk(app, http, {} if authorization is None else {"Authorization": authorization})

    found = asyncio.run(scenario())
    assert len(found) == 5 and set(found.values()) == {(401, "unauthenticated")}


def test_a_suppliers_person_gets_in() -> None:
    async def scenario() -> tuple[int, str]:
        async with the_portal() as http:
            headers = {"Authorization": f"Bearer {supplier_token(aud='horizon-portal', resource_access={})}"}
            return (await walk(http._transport.app, http, headers))[f"GET {PREFIX}/customers"]

    assert asyncio.run(scenario()) == (500, "internal_error")  # past the door there is no database here


@pytest.mark.parametrize("place", [-1, 2**31, 10**19])
def test_a_place_that_no_line_can_have_is_refused(place: int) -> None:
    async def scenario() -> tuple[int, str]:
        tenant, forecast = str(uuid.uuid4()), str(uuid.uuid4())
        made = encode_cursor(query_digest("portal.lines", tenant, forecast), [place])
        async with the_portal() as http:
            http._transport.app.state.unit_of_work = UnitOfWork(create_database_engine(load_settings()))  # not asked
            path = f"{PREFIX}/customers/{tenant}/forecasts/{forecast}/lines"
            found = await http.get(
                path, params={"cursor": made}, headers={"Authorization": f"Bearer {supplier_token()}"}
            )
        return found.status_code, found.json()["code"]

    assert asyncio.run(scenario()) == (400, "invalid_cursor")


def test_a_portal_without_an_issuer_lets_nobody_in() -> None:
    answer = TestClient(portal.create_app(load_settings())).get(
        f"{PREFIX}/customers", headers={"Authorization": f"Bearer {supplier_token()}"}
    )
    assert answer.status_code == 401


def test_every_route_asks_who_it_is_and_declares_its_errors_and_audit() -> None:
    app = portal.create_app(load_settings())
    for route in iter_route_contexts(app.routes):
        if route.path in OPEN:
            continue
        original = route.original_route
        assert isinstance(original, APIRoute) and str(route.path).startswith(f"{PREFIX}/"), route.path
        assert person in set(calls(route.dependant)), route.path
        assert declared_errors(original.endpoint) is not None, route.path
        assert "GET" in (route.methods or ()) or audited_actions(original.endpoint), route.path
    assert contract_violations(app, prefix=PREFIX) == []


def test_the_committed_contract_is_the_portals_and_no_customer_reads_it() -> None:
    stale = "api/portal.openapi.yaml is out of date: run `uv run --project backend python -m horizon_portal.openapi`"
    assert openapi.contract_path() == API / "portal.openapi.yaml"
    assert openapi.contract_path().read_bytes() == openapi.render().encode(), stale
    contract = yaml.safe_load((API / "openapi.yaml").read_text(encoding="utf-8"))
    assert not [path for path in contract["paths"] if "portal" in path]
