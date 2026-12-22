"""Sign-in against the local Keycloak with the realm of infra/keycloak, and the API accepting its tokens.

The login is the browser's (Authorization Code + PKCE through the real login form); no test uses a password
grant, which the realm refuses. Users and organizations are synthetic and new per test."""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from keycloak_support import (
    ISSUER,
    KEYCLOAK,
    REALM_FILE,
    REDIRECT,
    WEB_CLIENT,
    Admin,
    Browser,
    User,
    browser_login,
)

from horizon.core.http.access_tokens import AccessTokenVerifier, Caller
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import Unauthenticated
from horizon.core.http.identity import Identity
from horizon.core.http.problems import install_problem_handlers

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def admin(local_keycloak: None) -> Iterator[Admin]:
    keycloak = Admin()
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


def test_the_profile_scope_names_the_user(admin: Admin) -> None:
    user, other = admin.tenant_user(), admin.tenant_user()

    with Browser() as browser:
        named = browser.sign_in(user, scope="openid profile organization")

    assert named.tokens is not None
    with_profile, without = verify(named.tokens["access_token"], access_token(other))
    assert isinstance(with_profile, Caller) and isinstance(without, Caller)
    assert (with_profile.display_name, with_profile.tenant.tenant_id) == ("Synthetic User", user.tenant_id)
    assert without.display_name is None


def test_users_of_two_tenants_each_get_their_own(admin: Admin) -> None:
    first, second = admin.tenant_user(), admin.tenant_user()

    callers = verify(access_token(first), access_token(second))

    assert [caller.tenant.tenant_id for caller in callers if isinstance(caller, Caller)] == [
        first.tenant_id,
        second.tenant_id,
    ]


def test_a_user_in_no_organization_is_refused(admin: Admin) -> None:
    (outcome,) = verify(access_token(admin.user()))

    assert isinstance(outcome, Unauthenticated)


def tenant_of(token: str) -> uuid.UUID | None:
    (outcome,) = verify(token)
    return outcome.tenant.tenant_id if isinstance(outcome, Caller) else None


def member_of_two(admin: Admin) -> tuple[User, dict[uuid.UUID, str]]:
    """A user of two tenants, and the organization alias of each tenant."""
    tenants = {uuid.uuid4(): "", uuid.uuid4(): ""}
    organizations = {tenant: admin.organization(tenant) for tenant in tenants}
    user = admin.user(*organizations.values())
    return user, {tenant: admin.alias(organization) for tenant, organization in organizations.items()}


def test_a_user_in_several_organizations_chooses_one(admin: Admin) -> None:
    user, aliases = member_of_two(admin)
    first, second = list(aliases)

    with Browser() as browser:
        signed_in = browser.sign_in(user, scope="openid organization")  # the password first, no choice yet
        chosen = browser.sign_in(user, scope="openid organization", choose=aliases[second])

    assert signed_in.asked_password and signed_in.offered == ()
    assert signed_in.tokens is not None and not claims(signed_in.tokens["access_token"]).get("tenant_organizations")
    assert not chosen.asked_password and sorted(chosen.offered) == sorted(aliases.values())
    assert chosen.tokens is not None and list(claims(chosen.tokens["access_token"])["tenant_organizations"]) == [
        aliases[second]
    ]
    assert tenant_of(chosen.tokens["access_token"]) == second != first


def test_a_user_in_one_organization_is_not_asked(admin: Admin) -> None:
    user = admin.tenant_user()

    with Browser() as browser:
        signed_in = browser.sign_in(user, scope="openid organization")
        again = browser.sign_in(user, scope="openid organization")

    for result in (signed_in, again):
        assert result.offered == () and result.tokens is not None
        assert tenant_of(result.tokens["access_token"]) == user.tenant_id


def test_the_choice_is_never_offered_before_the_password(admin: Admin) -> None:
    user, _ = member_of_two(admin)

    with Browser() as browser:
        result = browser.sign_in(user, scope="openid organization")

    assert result.asked_password and result.offered == ()  # no list of a user's tenants to a stranger


def test_signing_in_again_switches_tenant_without_a_password(admin: Admin) -> None:
    user, aliases = member_of_two(admin)
    first, second = list(aliases)

    with Browser() as browser:
        browser.sign_in(user, scope=f"openid organization:{aliases[first]}")
        switched = browser.sign_in(user, scope=f"openid organization:{aliases[second]}")
        back = browser.sign_in(user, scope=f"openid organization:{aliases[first]}")

    assert not switched.asked_password and switched.tokens is not None
    assert tenant_of(switched.tokens["access_token"]) == second
    assert not back.asked_password and back.tokens is not None
    assert tenant_of(back.tokens["access_token"]) == first


def test_asking_for_every_organization_names_them(admin: Admin) -> None:
    """What the web app asks at every page load, with the password at first and then within the SSO session: a user
    of one gets a usable token, a user of several learns there is a choice."""
    one = admin.tenant_user()
    two, aliases = member_of_two(admin)
    every = "openid profile organization:*"

    with Browser() as browser:
        single = [browser.sign_in(one, scope=every), browser.sign_in(one, scope=every)]
    with Browser() as browser:
        several = [browser.sign_in(two, scope=every), browser.sign_in(two, scope=every)]

    for results in (single, several):
        assert [result.asked_password for result in results] == [True, False]
        assert all(result.offered == () for result in results)  # no selection page
    for result in single:
        assert result.tokens is not None and tenant_of(result.tokens["access_token"]) == one.tenant_id
    for result in several:
        assert result.tokens is not None
        assert sorted(claims(result.tokens["access_token"])["tenant_organizations"]) == sorted(aliases.values())
        assert tenant_of(result.tokens["access_token"]) is None


def test_a_refresh_keeps_the_chosen_tenant(admin: Admin) -> None:
    user, aliases = member_of_two(admin)
    _, second = list(aliases)
    with Browser() as browser:
        result = browser.sign_in(user, scope=f"openid organization:{aliases[second]}")
    assert result.tokens is not None

    refreshed = httpx.post(
        f"{ISSUER}/protocol/openid-connect/token",
        data={"grant_type": "refresh_token", "client_id": WEB_CLIENT, "refresh_token": result.tokens["refresh_token"]},
    ).raise_for_status()

    assert tenant_of(refreshed.json()["access_token"]) == second


def test_an_organization_the_user_is_not_in_cannot_be_chosen(admin: Admin) -> None:
    user, _ = member_of_two(admin)
    other = admin.alias(admin.organization(uuid.uuid4()))

    with Browser() as browser:
        browser.sign_in(user, scope="openid organization")
        picked = browser.sign_in(user, scope="openid organization", choose=other)  # a forged selection
        named = browser.sign_in(user, scope=f"openid organization:{other}")

    assert picked.offered  # the selection page was there, and got an alias it did not offer
    for result in (picked, named):
        assert result.tokens is None or not claims(result.tokens["access_token"]).get("tenant_organizations")


def test_a_token_naming_two_organizations_is_refused(admin: Admin) -> None:
    user, aliases = member_of_two(admin)

    with Browser() as browser:
        browser.sign_in(user)
        everything = browser.sign_in(user, scope="openid organization:*")

    assert everything.tokens is not None
    assert sorted(claims(everything.tokens["access_token"])["tenant_organizations"]) == sorted(aliases.values())
    assert tenant_of(everything.tokens["access_token"]) is None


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


@pytest.mark.parametrize("forced", [{"prompt": "login"}, {"max_age": "1"}])
@pytest.mark.parametrize("scope", ["openid organization", "openid organization:{alias}"])
def test_forced_re_authentication_still_asks_for_the_password(admin: Admin, forced: dict[str, str], scope: str) -> None:
    user, aliases = member_of_two(admin)
    alias = next(iter(aliases.values()))

    with Browser() as browser:
        browser.sign_in(user)
        if "max_age" in forced:
            time.sleep(2)  # the session is now older than max_age (Keycloak counts whole seconds)
        again = browser.sign_in(user, scope=scope.format(alias=alias), choose=alias, parameters=forced)

    assert again.asked_password


def test_the_organization_step_does_not_skip_the_second_factor(admin: Admin) -> None:
    tenant = uuid.uuid4()
    organization = admin.organization(tenant)
    tenant_admin = admin.user(organization, roles=("tenant-admin",), tenant_id=tenant)

    with Browser() as browser:
        assert browser.sign_in(tenant_admin).tokens is not None  # signed in with OTP: an SSO session
        forced = browser.sign_in(
            tenant_admin,
            scope=f"openid organization:{admin.alias(organization)}",
            parameters={"prompt": "login"},
            answer_otp=False,
        )

    assert forced.asked_password and forced.tokens is None and 'name="otp"' in forced.page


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
