"""The platform admins' realm on the local Keycloak (issue #114, ADR-0031): what it asks for, and what it issues."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from horizon.core.settings import load_settings

pytestmark = pytest.mark.integration

KEYCLOAK = "http://127.0.0.1:8080"
REALM = f"{KEYCLOAK}/realms/horizon-platform"
ADMIN = f"{KEYCLOAK}/admin/realms/horizon-platform"


@pytest.fixture(scope="module")
def admin(local_keycloak: None) -> Iterator[httpx.Client]:
    token = httpx.post(
        f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
        data={"client_id": "admin-cli", "grant_type": "password", "username": "admin", "password": "admin"},
    ).raise_for_status()
    with httpx.Client(headers={"Authorization": f"Bearer {token.json()['access_token']}"}, timeout=30) as http:
        yield http


@pytest.fixture
def person(admin: httpx.Client) -> Iterator[dict[str, str]]:
    """A synthetic platform admin with a password and no key."""
    email, password = f"p-{secrets.token_hex(6)}@example.test", secrets.token_urlsafe(18)
    made = admin.post(
        f"{ADMIN}/users",
        json={
            "email": email,
            "firstName": "Synthetic",
            "lastName": "Admin",
            "enabled": True,
            "emailVerified": True,
            "credentials": [{"type": "password", "value": password, "temporary": False}],
        },
    ).raise_for_status()
    user = made.headers["location"]
    client = client_id(admin, "horizon-console")
    role = admin.get(f"{ADMIN}/clients/{client}/roles/platform-admin").raise_for_status().json()
    admin.post(f"{user}/role-mappings/clients/{client}", json=[role]).raise_for_status()
    yield {"id": user.rsplit("/", 1)[1], "username": email, "password": password}
    admin.delete(user).raise_for_status()


def client_id(admin: httpx.Client, name: str) -> str:
    found = admin.get(f"{ADMIN}/clients", params={"clientId": name}).raise_for_status().json()
    return str(found[0]["id"])


def test_the_password_is_not_enough_to_sign_in(admin: httpx.Client, person: dict[str, str]) -> None:
    with httpx.Client(follow_redirects=False, timeout=30) as browser:
        page = browser.get(
            f"{REALM}/protocol/openid-connect/auth",
            params={
                "client_id": "horizon-console-web",
                "response_type": "code",
                "scope": "openid",
                "redirect_uri": "http://localhost:5174/callback",
                "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                "code_challenge_method": "S256",
            },
        ).raise_for_status()
        action = page.text.split('id="kc-form-login"', 1)[1].split('action="', 1)[1].split('"', 1)[0]
        answer = browser.post(
            action.replace("&amp;", "&"),
            data={"username": person["username"], "password": person["password"]},
            # Keycloak's cookies are Secure, which httpx does not send over the local stack's http
            headers={"Cookie": "; ".join(f"{name}={value}" for name, value in page.cookies.items())},
        )
        assert answer.status_code == 302 and "code=" not in answer.headers["location"]
        # no key yet: it is registered now, before any code or token
        assert "execution=webauthn-register" in answer.headers["location"]


def test_an_offline_session_is_refused(admin: httpx.Client) -> None:
    answer = httpx.get(
        f"{REALM}/protocol/openid-connect/auth",
        params={
            "client_id": "horizon-console-web",
            "response_type": "code",
            "scope": "openid offline_access",
            "redirect_uri": "http://localhost:5174/callback",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
        },
    )

    assert answer.status_code == 302 and "error=invalid_scope" in answer.headers["location"]


@pytest.mark.parametrize("client", ["admin-cli", "horizon-console-web"])
def test_no_client_signs_in_with_a_password_alone(person: dict[str, str], client: str) -> None:
    answer = httpx.post(
        f"{REALM}/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": client,
            "username": person["username"],
            "password": person["password"],
        },
    )

    assert answer.status_code in (400, 401) and "access_token" not in answer.text


def test_a_token_carries_what_the_console_checks(admin: httpx.Client, person: dict[str, str]) -> None:
    web = client_id(admin, "horizon-console-web")
    claims: dict[str, Any] = (
        admin.get(
            f"{ADMIN}/clients/{web}/evaluate-scopes/generate-example-access-token",
            params={"userId": person["id"], "scope": "openid"},
        )
        .raise_for_status()
        .json()
    )

    # By a name, not by the IP address the other realm has: a browser takes no security key there (issue #548).
    assert claims["iss"] == load_settings().platform_oidc_issuer == "http://localhost:8080/realms/horizon-platform"
    assert claims["azp"] == "horizon-console-web"
    assert "horizon-console" in ([claims["aud"]] if isinstance(claims["aud"], str) else claims["aud"])
    assert claims["resource_access"]["horizon-console"]["roles"] == ["platform-admin"]
    assert claims["sub"] == person["id"]
    assert claims["exp"] - claims["iat"] == 270
    assert "tenant_organizations" not in claims
