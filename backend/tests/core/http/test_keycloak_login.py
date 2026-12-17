"""Sign-in against the local Keycloak with the realm of infra/keycloak, and the API accepting its tokens.

The login is the browser's (Authorization Code + PKCE through the real login form); no test uses a password
grant, which the realm refuses. Users and organizations are synthetic and new per test."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from keycloak_support import ISSUER, KEYCLOAK, REALM_FILE, REDIRECT, WEB_CLIENT, Admin, User, browser_login

from horizon.core.http.access_tokens import AccessTokenVerifier, Caller
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import Unauthenticated
from horizon.core.http.identity import Identity
from horizon.core.http.problems import install_problem_handlers

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def admin() -> Iterator[Admin]:
    keycloak = Admin()
    keycloak.ensure_realm()
    yield keycloak
    keycloak.close()


def claims(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    return dict(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))))


def verify(*tokens: str) -> list[Caller | Unauthenticated]:
    """Verify tokens as the API does: the realm's keys, fetched from Keycloak."""

    async def scenario() -> list[Caller | Unauthenticated]:
        async with httpx.AsyncClient(timeout=5) as http:
            verifier = AccessTokenVerifier(issuer=ISSUER, audience="horizon-api", http=http)
            outcomes: list[Caller | Unauthenticated] = []
            for token in tokens:
                try:
                    outcomes.append(await verifier.verify(f"Bearer {token}"))
                except Unauthenticated as exc:
                    outcomes.append(exc)
            return outcomes

    return asyncio.run(scenario())


def access_token(user: User) -> str:
    result = browser_login(user)
    assert result.tokens is not None, "the login did not complete"
    return result.tokens["access_token"]


def test_the_realm_is_the_one_in_the_repository(admin: Admin) -> None:
    expected = json.loads(REALM_FILE.read_text(encoding="utf-8"))
    realm = admin.realm()
    for setting in (
        "organizationsEnabled",
        "accessTokenLifespan",
        "revokeRefreshToken",
        "refreshTokenMaxReuse",
        "bruteForceProtected",
        "registrationAllowed",
        "browserFlow",
        "defaultSignatureAlgorithm",
    ):
        assert realm[setting] == expected[setting], setting
    web = admin.client(WEB_CLIENT)
    assert (web["publicClient"], web["standardFlowEnabled"]) == (True, True)
    assert (web["directAccessGrantsEnabled"], web["implicitFlowEnabled"], web["serviceAccountsEnabled"]) == (
        False,
        False,
        False,
    )
    assert web["attributes"]["pkce.code.challenge.method"] == "S256"  # type: ignore[index]


def test_a_user_signs_in_and_the_api_binds_their_tenant(admin: Admin) -> None:
    user = admin.tenant_user(roles=("demand-planner",))
    token = access_token(user)

    (caller,) = verify(token)

    assert isinstance(caller, Caller)
    assert caller.tenant.tenant_id == user.tenant_id
    assert caller.user_id == user.id
    assert caller.roles == frozenset({"demand-planner"})
    token_claims = claims(token)
    # 270 s, so with the API's clock skew a token, revoked or not, is accepted at most 5 minutes (08 §2)
    assert token_claims["exp"] - token_claims["iat"] == 270
    assert "email" not in token_claims and "name" not in token_claims  # no personal data unless asked for


def test_users_of_two_tenants_each_get_their_own(admin: Admin) -> None:
    first, second = admin.tenant_user(), admin.tenant_user()

    callers = verify(access_token(first), access_token(second))

    assert [caller.tenant.tenant_id for caller in callers if isinstance(caller, Caller)] == [
        first.tenant_id,
        second.tenant_id,
    ]


def test_a_user_in_no_or_several_organizations_is_refused(admin: Admin) -> None:
    alone = admin.user()
    both = admin.user(admin.organization(uuid.uuid4()), admin.organization(uuid.uuid4()))

    outcomes = verify(access_token(alone), access_token(both))

    assert all(isinstance(outcome, Unauthenticated) for outcome in outcomes)


def test_the_api_serves_a_signed_in_user(admin: Admin) -> None:
    user = admin.tenant_user()
    token = access_token(user)

    async def scenario() -> httpx.Response:
        async with httpx.AsyncClient(timeout=5) as http:
            app = FastAPI()
            install_problem_handlers(app)
            app.state.token_verifier = AccessTokenVerifier(issuer=ISSUER, audience="horizon-api", http=http)
            app.state.rate_limiter = None
            router = api_router()

            @router.get("/me")
            async def me(identity: Identity) -> dict[str, str]:
                return {"tenant": str(identity.tenant.tenant_id)}

            app.include_router(router)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as client:
                return await client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})

    response = asyncio.run(scenario())
    assert (response.status_code, response.json()) == (200, {"tenant": str(user.tenant_id)})


def test_a_tenant_admin_must_set_up_a_second_factor(admin: Admin) -> None:
    tenant_admin = admin.tenant_user(roles=("tenant-admin",))

    blocked = browser_login(tenant_admin)
    assert blocked.tokens is None and 'name="totpSecret"' in blocked.page  # no token before OTP is set up

    enrolled = browser_login(tenant_admin, set_up_otp=True)
    assert enrolled.tokens is not None and enrolled.otp_secret is not None

    without_code = browser_login(tenant_admin)
    assert without_code.tokens is None and 'name="otp"' in without_code.page  # every later login asks for it
    with_code = browser_login(tenant_admin, otp_secret=enrolled.otp_secret)
    assert with_code.tokens is not None


def test_other_users_are_not_asked_for_a_second_factor(admin: Admin) -> None:
    assert browser_login(admin.tenant_user(roles=("viewer",))).tokens is not None


def test_password_grant_and_implicit_flow_are_refused(admin: Admin) -> None:
    user = admin.tenant_user()
    password_grant = httpx.post(
        f"{ISSUER}/protocol/openid-connect/token",
        data={"grant_type": "password", "client_id": WEB_CLIENT, "username": user.username, "password": user.password},
    )
    implicit = httpx.get(
        f"{ISSUER}/protocol/openid-connect/auth",
        params={"client_id": WEB_CLIENT, "response_type": "token", "redirect_uri": REDIRECT, "nonce": "n"},
    )

    assert password_grant.status_code in (400, 401) and password_grant.json()["error"] == "unauthorized_client"
    assert "access_token" not in implicit.headers.get("location", "")
    assert implicit.status_code == 302 and "error=unauthorized_client" in implicit.headers["location"]


def test_a_refresh_token_works_once(admin: Admin) -> None:
    result = browser_login(admin.tenant_user())
    assert result.tokens is not None

    def refresh(token: str) -> httpx.Response:
        return httpx.post(
            f"{ISSUER}/protocol/openid-connect/token",
            data={"grant_type": "refresh_token", "client_id": WEB_CLIENT, "refresh_token": token},
        )

    first = refresh(result.tokens["refresh_token"])
    replayed = refresh(result.tokens["refresh_token"])

    assert first.status_code == 200 and first.json()["refresh_token"] != result.tokens["refresh_token"]
    assert (replayed.status_code, replayed.json()["error"]) == (400, "invalid_grant")  # rotation: reuse fails


def test_a_token_from_another_realm_is_refused(admin: Admin) -> None:
    master = httpx.post(
        f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
        data={"client_id": "admin-cli", "grant_type": "password", "username": "admin", "password": "admin"},
    ).raise_for_status()

    (outcome,) = verify(master.json()["access_token"])

    assert isinstance(outcome, Unauthenticated)
