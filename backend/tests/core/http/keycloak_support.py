"""The local Keycloak of infra/docker/compose.yaml, for integration tests: synthetic tenants and users made
through the admin API, and a real browser login (Authorization Code + PKCE) driven with httpx.

Every user and organization is new per test (random names and passwords), so tests never depend on each other
or on fixed credentials. The admin credentials are the compose defaults of the local stack."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import struct
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

KEYCLOAK = "http://127.0.0.1:8080"
REALM = "horizon"
ISSUER = f"{KEYCLOAK}/realms/{REALM}"
WEB_CLIENT = "horizon-web"
REDIRECT = "http://localhost:5173/callback"
_ADMIN = ("admin", "admin")  # KC_BOOTSTRAP_ADMIN_* defaults of the local stack, never used elsewhere
REALM_FILE = Path(__file__).resolve().parents[4] / "infra/keycloak/horizon-realm.json"
_ANY_FORM_ACTION = re.compile(r'<form[^>]*action="([^"]+)"')
_TOTP_SECRET = re.compile(r'name="totpSecret"[^>]*value="([^"]+)"|value="([^"]+)"[^>]*name="totpSecret"')
_FORM_ACTION = re.compile(
    r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"|<form[^>]*action="([^"]+)"[^>]*id="kc-form-login"'
)


@dataclass(frozen=True)
class User:
    id: str
    username: str
    password: str
    tenant_id: uuid.UUID | None


def keycloak_is_up() -> bool:
    try:
        return httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def totp(secret: str, at: float | None = None) -> str:
    """RFC 6238 code (SHA-1, 6 digits, 30 s), as the realm's OTP policy. Keycloak keys it with the secret's
    bytes as shown in its setup form's `totpSecret` field."""
    counter = int((time.time() if at is None else at) // 30)
    digest = hmac.new(secret.encode(), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


class Admin:
    """The realm's admin API, as the local bootstrap admin."""

    def __init__(self) -> None:
        token = httpx.post(
            f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
            data={"client_id": "admin-cli", "grant_type": "password", "username": _ADMIN[0], "password": _ADMIN[1]},
        ).raise_for_status()
        headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
        self._root = httpx.Client(base_url=f"{KEYCLOAK}/admin/realms", headers=headers, timeout=30)
        self._http = httpx.Client(base_url=f"{KEYCLOAK}/admin/realms/{REALM}", headers=headers, timeout=10)
        self._created: list[str] = []  # admin API paths of what the tests made, deleted on close

    def ensure_realm(self) -> None:
        """Import the realm file unless the realm exists: Compose imports it on start (`--import-realm`); CI's
        service container starts before the checkout, so the tests import the same file here."""
        if self._root.get(f"/{REALM}").status_code == 404:
            self._root.post("", json=json.loads(REALM_FILE.read_text(encoding="utf-8"))).raise_for_status()

    def realm(self) -> dict[str, object]:
        return dict(self._root.get(f"/{REALM}").raise_for_status().json())

    def client(self, client_id: str) -> dict[str, object]:
        return dict(self._http.get("/clients", params={"clientId": client_id}).raise_for_status().json()[0])

    def organization(self, tenant_id: uuid.UUID | str | None, *, attributes: dict[str, list[str]] | None = None) -> str:
        alias = f"t-{secrets.token_hex(6)}"
        attrs = attributes if attributes is not None else {"tenant_id": [str(tenant_id)]}
        response = self._http.post(
            "/organizations",
            json={
                "name": alias,
                "alias": alias,
                "enabled": True,
                "attributes": attrs,
                "domains": [{"name": f"{alias}.example.test"}],
            },
        ).raise_for_status()
        organization = response.headers["location"].rsplit("/", 1)[1]
        self._created.append(f"/organizations/{organization}")
        return organization

    def get(self, path: str, **params: str) -> object:
        """A JSON answer of the realm's admin API; `None` for 404."""
        response = self._http.get(path, params=params)
        return None if response.status_code == 404 else response.raise_for_status().json()

    def post(self, path: str, body: object) -> None:
        """Send a JSON body to the realm's admin API; any refusal fails the test."""
        self._http.post(path, json=body).raise_for_status()

    def track(self, path: str) -> None:
        """Delete this admin API path on close, as what the tests made themselves."""
        self._created.append(path)

    def user(
        self, *organizations: str, roles: tuple[str, ...] = ("viewer",), tenant_id: uuid.UUID | None = None
    ) -> User:
        username = f"u-{secrets.token_hex(6)}"
        password = secrets.token_urlsafe(18)
        response = self._http.post(
            "/users",
            json={
                "username": username,
                "email": f"{username}@example.test",
                "firstName": "Synthetic",
                "lastName": "User",
                "enabled": True,
                "emailVerified": True,
                "credentials": [{"type": "password", "value": password, "temporary": False}],
            },
        ).raise_for_status()
        user_id = response.headers["location"].rsplit("/", 1)[1]
        self._created.append(f"/users/{user_id}")
        for organization in organizations:
            self._http.post(f"/organizations/{organization}/members", json=user_id).raise_for_status()
        api = self._http.get("/clients", params={"clientId": "horizon-api"}).raise_for_status().json()[0]["id"]
        mapped = [self._http.get(f"/clients/{api}/roles/{role}").raise_for_status().json() for role in roles]
        if mapped:
            self._http.post(f"/users/{user_id}/role-mappings/clients/{api}", json=mapped).raise_for_status()
        return User(user_id, username, password, tenant_id)

    def tenant_user(self, roles: tuple[str, ...] = ("viewer",)) -> User:
        tenant = uuid.uuid4()
        return self.user(self.organization(tenant), roles=roles, tenant_id=tenant)

    def close(self) -> None:
        """Delete what the tests made, so the local realm does not grow with every run."""
        for path in reversed(self._created):
            self._http.delete(path)
        self._http.close()
        self._root.close()


@dataclass(frozen=True)
class LoginResult:
    tokens: dict[str, str] | None  # the token response when the login completed
    page: str  # otherwise the page Keycloak showed after the password (an OTP form, an error)
    otp_secret: str | None = None  # the secret this login set up, when it set up OTP


def browser_login(
    user: User, *, client_id: str = WEB_CLIENT, set_up_otp: bool = False, otp_secret: str | None = None
) -> LoginResult:
    """Sign in as a browser does: authorization request with PKCE, the login form, then the code exchange.
    With `set_up_otp` an OTP setup page is completed; with `otp_secret` an OTP form is answered (with the code of
    the next period, which the realm's look-ahead accepts and which no earlier login used)."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    with httpx.Client(timeout=10, follow_redirects=False) as browser:
        page = browser.get(
            f"{ISSUER}/protocol/openid-connect/auth",
            params={
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": REDIRECT,
                "scope": "openid",
                "state": secrets.token_urlsafe(8),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        match = _FORM_ACTION.search(page.text)
        assert match, f"no login form ({page.status_code})"
        action = html.unescape(match.group(1) or match.group(2))
        # Keycloak's session cookies are Secure, which httpx does not send over the local stack's http: send them.
        jar = "; ".join(f"{cookie.name}={cookie.value}" for cookie in browser.cookies.jar)
        answer = browser.post(
            action,
            data={"username": user.username, "password": user.password, "credentialId": ""},
            headers={"Cookie": jar},
        )
        set_up: str | None = None
        for _ in range(5):
            location = answer.headers.get("location", "")
            if answer.status_code == 302 and location.startswith(KEYCLOAK):  # a required action, an OTP step
                answer = browser.get(location, headers={"Cookie": jar})
                continue
            if answer.status_code != 200:
                break
            secret_match = _TOTP_SECRET.search(answer.text)
            form = _ANY_FORM_ACTION.search(answer.text)
            if secret_match and set_up_otp and form:
                set_up = html.unescape(secret_match.group(1) or secret_match.group(2))
                fields = {"totp": totp(set_up), "totpSecret": set_up, "userLabel": "synthetic", "mode": "manual"}
            elif not secret_match and otp_secret and form and 'name="otp"' in answer.text:
                fields = {"otp": totp(otp_secret, time.time() + 30)}
            else:
                break
            answer = browser.post(html.unescape(form.group(1)), data=fields, headers={"Cookie": jar})
        location = answer.headers.get("location", "")
        if answer.status_code != 302 or not location.startswith(REDIRECT):
            return LoginResult(None, answer.text, set_up)
        code = parse_qs(urlparse(location).query)["code"][0]
        tokens = browser.post(
            f"{ISSUER}/protocol/openid-connect/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        ).raise_for_status()
        return LoginResult(tokens.json(), "", set_up)
