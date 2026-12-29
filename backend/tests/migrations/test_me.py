"""`GET /v1/me` across tenants (issue #253): signed tokens through the real app, on a migrated throwaway database.
Only the token chooses the tenant whose record is read; that RLS hides the others is proved in `test_tenancy.py`.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from test_ingestion import new_tenant

from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app

pytestmark = pytest.mark.integration

ISSUER = "https://id.example.test/realms/horizon"
AUDIENCE = "horizon-api"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _keys(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/.well-known/openid-configuration"):
        return httpx.Response(200, json={"issuer": ISSUER, "jwks_uri": f"{ISSUER}/certs"})
    public = json.loads(RSAAlgorithm.to_jwk(KEY.public_key()))
    return httpx.Response(200, json={"keys": [{**public, "kid": "k1", "use": "sig", "alg": "RS256"}]})


def signed_in(tenant: TenantContext, user: str, name: str, *roles: str) -> dict[str, str]:
    """The header of a user signed in to this tenant."""
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": user,
        "typ": "Bearer",
        "iat": now,
        "exp": now + 270,
        "name": name,
        "tenant_organizations": {"org": {"tenant_id": [str(tenant.tenant_id)]}},
        "resource_access": {AUDIENCE: {"roles": list(roles)}},
    }
    return {"Authorization": f"Bearer {jwt.encode(claims, KEY, algorithm='RS256', headers={'kid': 'k1'})}"}


def test_me_describes_only_the_caller_in_their_active_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> tuple[TenantContext, TenantContext, list[httpx.Response]]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        ana_at_acme = signed_in(acme, "user-ana", "Ana", "viewer")
        ana_at_globex = signed_in(globex, "user-ana", "Ana", "approver")  # the same user, switched tenant
        bruno = signed_in(globex, "user-bruno", "Bruno", "tenant-admin")
        app = create_app(load_settings())
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.MockTransport(_keys)) as provider,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            app.state.token_verifier = AccessTokenVerifier(issuer=ISSUER, audience=AUDIENCE, http=provider)
            answers = [await http.get("/v1/me", headers=caller) for caller in (ana_at_acme, ana_at_globex, bruno)]
            answers.append(  # nothing but the token chooses the tenant or the user
                await http.get(
                    "/v1/me",
                    params={"tenant_id": str(globex.tenant_id), "user_id": "user-bruno"},
                    headers={**ana_at_acme, "X-Tenant-Id": str(globex.tenant_id)},
                )
            )
            answers.append(await http.get("/v1/me", headers=ana_at_acme))  # now from the tenant cache
            return acme, globex, answers

    acme, globex, answers = asyncio.run(scenario())

    assert [answer.status_code for answer in answers] == [200] * 5
    at_acme, at_globex, bruno, spoofed, cached = (answer.json() for answer in answers)
    assert at_acme == {
        "user_id": "user-ana",
        "display_name": "Ana",
        "tenant": {"id": str(acme.tenant_id), "name": "Acme"},
        "roles": ["viewer"],
        "permissions": ["data.read"],
        "locale": None,
        "data_scope": {"limits": []},
    }
    assert at_globex["tenant"] == bruno["tenant"] == {"id": str(globex.tenant_id), "name": "Globex"}
    assert (at_globex["user_id"], at_globex["roles"]) == ("user-ana", ["approver"])
    assert (bruno["user_id"], bruno["display_name"], bruno["roles"]) == ("user-bruno", "Bruno", ["tenant-admin"])
    assert spoofed == cached == at_acme
