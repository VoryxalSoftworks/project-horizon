"""The local Keycloak of infra/docker/compose.yaml, for integration tests: synthetic tenants and users made
through the admin API, and a real browser login (Authorization Code + PKCE) driven with httpx.

Every user and organization is new per test (random names and passwords), so tests never depend on each other
or on fixed credentials. The admin credentials are the compose defaults of the local stack. Every local account
signs in with a second factor, so a user is made with an OTP credential unless the test asks otherwise; a
federated user comes from a second realm (`customer-…`, one per `Admin`) that stands in for a tenant's identity
provider. Mail that Keycloak sends is read from the local Mailpit."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import struct
import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

import httpx

KEYCLOAK = os.environ.get("HORIZON_TEST_KEYCLOAK", "http://127.0.0.1:8080")
REALM = "horizon"
ISSUER = f"{KEYCLOAK}/realms/{REALM}"
WEB_CLIENT = "horizon-web"
REDIRECT = "http://localhost:5173/callback"
_ADMIN = ("admin", "admin")  # KC_BOOTSTRAP_ADMIN_* defaults of the local stack, never used elsewhere
REALM_FILE = Path(__file__).resolve().parents[4] / "infra/keycloak/horizon-realm.json"
MAILPIT = os.environ.get("HORIZON_TEST_MAILPIT", "http://127.0.0.1:8025")
BROKER_SECRET = secrets.token_urlsafe(24)  # of the customer realm, which a test run makes and deletes
_PLACEHOLDER = re.compile(r"\$\{([A-Z0-9_]+)(?::([^}]*))?\}")
_ANY_FORM_ACTION = re.compile(r'<form[^>]*action="([^"]+)"')
_SAML_FIELD = re.compile(r'name="(SAMLResponse|RelayState)"\s+value="([^"]*)"', re.IGNORECASE)
_TOTP_SECRET = re.compile(r'name="totpSecret"[^>]*value="([^"]+)"|value="([^"]+)"[^>]*name="totpSecret"')
_FORM_ACTION = re.compile(
    r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"|<form[^>]*action="([^"]+)"[^>]*id="kc-form-login"'
)


SecondFactor = Literal["otp", "security key"]


def _customer_claim(name: str, kind: str, config: dict[str, str]) -> dict[str, object]:
    shown = {"claim.name": name, "id.token.claim": "true", "access.token.claim": "true", "userinfo.token.claim": "true"}
    return {"name": name, "protocol": "openid-connect", "protocolMapper": kind, "config": {**config, **shown}}


@dataclass(frozen=True)
class User:
    id: str
    username: str
    password: str
    tenant_id: uuid.UUID | None
    otp_secret: str | None = None  # the OTP credential it was made with, if any
    email: str = ""


def realm_file() -> dict[str, Any]:
    """The realm file as Keycloak imports it: `${NAME:default}` placeholders resolved from the environment, as
    `--import-realm` does. The admin API imports what it is sent, so CI's import needs them resolved here."""
    text = _PLACEHOLDER.sub(
        lambda found: os.environ.get(found.group(1), found.group(2) or ""), REALM_FILE.read_text(encoding="utf-8")
    )
    return dict(json.loads(text))


def keycloak_is_up() -> bool:
    try:
        return httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


_used_codes: set[tuple[str, str]] = set()


def fresh_totp(secret: str) -> str:
    """A code the realm accepts now (its look-ahead takes the previous, current and next period) that no earlier
    sign-in of this run used: Keycloak refuses a code used once."""
    for shift in (30, 0, -30):
        code = totp(secret, time.time() + shift)
        if (secret, code) not in _used_codes:
            _used_codes.add((secret, code))
            return code
    time.sleep(30)
    return fresh_totp(secret)


def _cose_p256() -> str:
    """A COSE EC2 P-256 public key (alg ES256), base64, as Keycloak stores a WebAuthn credential's key."""
    from cryptography.hazmat.primitives.asymmetric import ec

    numbers = ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    x, y = numbers.x.to_bytes(32, "big"), numbers.y.to_bytes(32, "big")
    cose = bytes([0xA5, 0x01, 0x02, 0x03, 0x26, 0x20, 0x01, 0x21, 0x58, 0x20]) + x + bytes([0x22, 0x58, 0x20]) + y
    return base64.b64encode(cose).decode()


def _credential(kind: SecondFactor, otp_secret: str) -> dict[str, str]:
    if kind == "otp":
        return {
            "type": "otp",
            "userLabel": "synthetic",
            "secretData": json.dumps({"value": otp_secret}),
            "credentialData": json.dumps(
                {"subType": "totp", "digits": 6, "counter": 0, "period": 30, "algorithm": "HmacSHA1"}
            ),
        }
    return {
        "type": "webauthn",
        "userLabel": "synthetic key",
        "secretData": "{}",
        "credentialData": json.dumps(
            {
                "aaguid": "00000000-0000-0000-0000-000000000000",
                "credentialId": base64.b64encode(secrets.token_bytes(32)).decode(),
                "counter": 0,
                "credentialPublicKey": _cose_p256(),
                "attestationStatementFormat": "none",
                "transports": [],
            }
        ),
    }


def totp(secret: str, at: float | None = None) -> str:
    """RFC 6238 code (SHA-1, 6 digits, 30 s), as the realm's OTP policy. Keycloak keys it with the secret's
    bytes as shown in its setup form's `totpSecret` field."""
    counter = int((time.time() if at is None else at) // 30)
    digest = hmac.new(secret.encode(), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


class _AdminToken(httpx.Auth):
    """The bootstrap admin's access token, renewed when Keycloak refuses it: it lives 60 seconds, less than some test
    modules take."""

    def __init__(self) -> None:
        self._token = ""

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = f"Bearer {self._token}"
        if self._token and (yield request).status_code != 401:
            return
        token = httpx.post(
            f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
            data={"client_id": "admin-cli", "grant_type": "password", "username": _ADMIN[0], "password": _ADMIN[1]},
        ).raise_for_status()
        self._token = token.json()["access_token"]
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


class Admin:
    """The realm's admin API, as the local bootstrap admin."""

    def __init__(self) -> None:
        self._auth = _AdminToken()
        self._root = httpx.Client(base_url=f"{KEYCLOAK}/admin/realms", auth=self._auth, timeout=30)
        self._http = httpx.Client(base_url=f"{KEYCLOAK}/admin/realms/{REALM}", auth=self._auth, timeout=10)
        self._created: list[str] = []  # admin API paths of what the tests made, deleted on close
        self._customer: httpx.Client | None = None
        self._made_customer_realm = False
        self._customer_realm = f"customer-{secrets.token_hex(4)}"  # each Admin's own: test modules can run at once

    def ensure_realm(self) -> None:
        """Import the realm file unless the realm exists: Compose imports it on start (`--import-realm`); CI's
        service container starts before the checkout. For a single process, as `keycloak_token.py` is: tests run in
        several, where two imports at once fail, so they take the fixture `local_keycloak` instead."""
        if self._root.get(f"/{REALM}").status_code == 404:
            self._root.post("", json=realm_file()).raise_for_status()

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

    def alias(self, organization: str) -> str:
        return str(self._http.get(f"/organizations/{organization}").raise_for_status().json()["alias"])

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
        self,
        *organizations: str,
        roles: tuple[str, ...] = ("viewer",),
        tenant_id: uuid.UUID | None = None,
        second_factor: SecondFactor | None = "otp",
        email_verified: bool = True,
        username: str | None = None,
    ) -> User:
        """A local account. It has the second factor named (none: it enrols at its first sign-in). The partial
        import is the admin API's only way to give a user an OTP or WebAuthn credential, or a user name that is not
        their address, as an account made before `registrationEmailAsUsername` has."""
        name = f"u-{secrets.token_hex(6)}"
        username = username or name
        password = secrets.token_urlsafe(18)
        otp_secret = secrets.token_hex(10) if second_factor == "otp" else None
        user_id = str(uuid.uuid4())
        credentials: list[dict[str, Any]] = [{"type": "password", "value": password, "temporary": False}]
        if second_factor is not None:
            credentials.append(_credential(second_factor, otp_secret or ""))
        email = f"{name}@example.test"
        self._http.post(
            "/partialImport",
            json={
                "ifResourceExists": "FAIL",
                "users": [
                    {
                        "id": user_id,
                        "username": username,
                        "email": email,
                        "firstName": "Synthetic",
                        "lastName": "User",
                        "enabled": True,
                        "emailVerified": email_verified,
                        "credentials": credentials,
                        # what POST /users gives; an import does not
                        "realmRoles": [f"default-roles-{REALM}"],
                        "groups": [group["path"] for group in self._http.get("/default-groups").json()],
                    }
                ],
            },
        ).raise_for_status()
        self._created.append(f"/users/{user_id}")
        for organization in organizations:
            self._http.post(f"/organizations/{organization}/members", json=user_id).raise_for_status()
        api = self._http.get("/clients", params={"clientId": "horizon-api"}).raise_for_status().json()[0]["id"]
        mapped = [self._http.get(f"/clients/{api}/roles/{role}").raise_for_status().json() for role in roles]
        if mapped:
            self._http.post(f"/users/{user_id}/role-mappings/clients/{api}", json=mapped).raise_for_status()
        return User(user_id, username, password, tenant_id, otp_secret, email)

    def tenant_user(self, roles: tuple[str, ...] = ("viewer",), second_factor: SecondFactor | None = "otp") -> User:
        tenant = uuid.uuid4()
        return self.user(self.organization(tenant), roles=roles, tenant_id=tenant, second_factor=second_factor)

    def credential_types(self, user: User) -> list[str]:
        return sorted(str(each["type"]) for each in self._http.get(f"/users/{user.id}/credentials").json())

    def identity_provider(self, organization: str) -> str:
        """Link a new OIDC identity provider, the customer realm, to the organization, as a tenant's single
        sign-on is set up. Its alias, for `kc_idp_hint`: the organization's (ADR-0032)."""
        issuer = self.customer_issuer()
        alias = self.alias(organization)
        self._http.post(
            "/identity-provider/instances",
            json={
                "alias": alias,
                "providerId": "oidc",
                "enabled": True,
                "trustEmail": True,
                "config": {
                    "issuer": issuer,
                    "authorizationUrl": f"{issuer}/protocol/openid-connect/auth",
                    "tokenUrl": f"{issuer}/protocol/openid-connect/token",
                    "jwksUrl": f"{issuer}/protocol/openid-connect/certs",
                    "useJwksUrl": "true",
                    "validateSignature": "true",
                    "clientId": "horizon-broker",
                    "clientSecret": BROKER_SECRET,
                    "clientAuthMethod": "client_secret_post",
                    "syncMode": "IMPORT",
                    "pkceEnabled": "true",
                    "pkceMethod": "S256",
                    "defaultScope": "openid email profile",
                },
            },
        ).raise_for_status()
        self._created.append(f"/identity-provider/instances/{alias}")
        self._http.post(f"/organizations/{organization}/identity-providers", json=alias).raise_for_status()
        return alias

    def customer_issuer(self) -> str:
        """The customer realm, made at the first call: it stands in for a tenant's identity provider, over OIDC and
        SAML."""
        if not self._made_customer_realm:
            self._root.post(
                "",
                json={
                    "realm": self._customer_realm,
                    "enabled": True,
                    "sslRequired": "none",
                    "clients": [
                        {
                            "clientId": "horizon-broker",
                            "enabled": True,
                            "publicClient": False,
                            "secret": BROKER_SECRET,
                            "standardFlowEnabled": True,
                            "redirectUris": [f"{ISSUER}/broker/*"],
                            "protocolMappers": [
                                _customer_claim("groups", "oidc-group-membership-mapper", {"full.path": "false"}),
                                _customer_claim("hd", "oidc-usermodel-attribute-mapper", {"user.attribute": "hd"}),
                            ],
                        },
                        {
                            "clientId": ISSUER,
                            "protocol": "saml",
                            "enabled": True,
                            "redirectUris": [f"{ISSUER}/broker/*"],
                            "attributes": {
                                "saml.assertion.signature": "true",
                                "saml.server.signature": "true",
                                "saml.client.signature": "false",
                                "saml.force.post.binding": "true",
                                "saml_force_name_id_format": "true",
                                "saml_name_id_format": "persistent",
                            },
                            "protocolMappers": [
                                {
                                    "name": "groups",
                                    "protocol": "saml",
                                    "protocolMapper": "saml-group-membership-mapper",
                                    "config": {"full.path": "false", "single": "true", "attribute.name": "groups"},
                                },
                                {
                                    "name": "email",
                                    "protocol": "saml",
                                    "protocolMapper": "saml-user-property-mapper",
                                    "config": {"user.attribute": "email", "attribute.name": "email"},
                                },
                            ],
                        },
                    ],
                },
            ).raise_for_status()
            self._made_customer_realm = True
            profile = f"/{self._customer_realm}/users/profile"  # so that a user can have `hd`
            fields = self._root.get(profile).raise_for_status().json()
            self._root.put(profile, json={**fields, "unmanagedAttributePolicy": "ENABLED"}).raise_for_status()
        return f"{KEYCLOAK}/realms/{self._customer_realm}"

    def set_customer_user(self, user: User, **values: object) -> None:
        """Change a user at the customer's provider."""
        path = f"/{self._customer_realm}/users/{user.id}"
        found = self._root.get(path).raise_for_status().json()
        self._root.put(path, json={**found, **values}).raise_for_status()

    def set_customer_groups(self, user: User, *names: str) -> None:
        """Make these the user's groups at the customer's provider."""
        realm = f"/{self._customer_realm}"
        for group in self._root.get(f"{realm}/users/{user.id}/groups").raise_for_status().json():
            self._root.delete(f"{realm}/users/{user.id}/groups/{group['id']}").raise_for_status()
        for name in names:
            self._root.post(f"{realm}/groups", json={"name": name})  # 409 when it is there
            found = self._root.get(f"{realm}/groups", params={"search": name, "exact": "true"}).json()
            self._root.put(f"{realm}/users/{user.id}/groups/{found[0]['id']}").raise_for_status()

    def certificate(self, *, of_customer: bool = True) -> str:
        """The certificate that the customer's provider signs with, or another realm's."""
        keys = self._root.get(f"/{self._customer_realm if of_customer else 'master'}/keys").raise_for_status().json()
        active = keys["active"]["RS256"]
        return next(str(each["certificate"]) for each in keys["keys"] if each["kid"] == active)

    def customer_user(self, organization: str, tenant_id: uuid.UUID | None = None, *, email: str | None = None) -> User:
        """A user of the customer's identity provider, with a password only: its MFA is the provider's. Their e-mail
        is in the organization's domain, if it has one, so their first sign-in makes them a member, as Keycloak
        does for a tenant's single sign-on."""
        domains = self._http.get(f"/organizations/{organization}").raise_for_status().json().get("domains") or []
        domain = domains[0]["name"] if domains else "customer.example.test"
        if self._customer is None:
            self._customer = httpx.Client(
                base_url=f"{KEYCLOAK}/admin/realms/{self._customer_realm}", auth=self._auth, timeout=10
            )
        username = f"f-{secrets.token_hex(6)}"
        password = secrets.token_urlsafe(18)
        response = self._customer.post(
            "/users",
            json={
                "username": username,
                "email": email or f"{username}@{domain}",
                "firstName": "Federated",
                "lastName": "User",
                "enabled": True,
                "emailVerified": True,
                "credentials": [{"type": "password", "value": password, "temporary": False}],
            },
        ).raise_for_status()
        return User(response.headers["location"].rsplit("/", 1)[1], username, password, tenant_id)

    def broker_user(self, alias: str, federated: User) -> str | None:
        """The id of the realm user that a federated sign-in made, if it made one."""
        found = self._http.get("/users", params={"idpAlias": alias, "idpUserId": federated.id}).json()
        if not found:
            return None
        self._created.append(f"/users/{found[0]['id']}")
        return str(found[0]["id"])

    def close(self) -> None:
        """Delete what the tests made, so the local realm does not grow with every run."""
        for path in reversed(self._created):
            self._http.delete(path)
        if self._customer is not None:
            self._customer.close()
        if self._made_customer_realm:
            self._root.delete(f"/{self._customer_realm}")
        self._http.close()
        self._root.close()


@dataclass(frozen=True)
class LoginResult:
    tokens: dict[str, str] | None  # the token response when the login completed
    page: str  # otherwise the page Keycloak showed after the password (an OTP form, an error)
    otp_secret: str | None = None  # the secret this login set up, when it set up OTP
    asked_password: bool = False  # Keycloak showed a password form
    offered: tuple[str, ...] = ()  # the organization aliases of the selection page, when it showed one


_ORGANIZATION_CHOICE = re.compile(r'name="kc.org"[^>]*value="([^"]*)"')
_ACTION_TOKEN = re.compile(r'href="([^"]*/login-actions/action-token[^"]*)"')
_RESET_LINK = re.compile(r'href="(/realms/[^"]*/login-actions/reset-credentials[^"]*)"')


class Browser:
    """One browser: its cookies, and so its Keycloak SSO session, last across sign-ins. Keycloak's cookies are
    Secure, which httpx does not send over the local stack's http, so the jar is kept here and sent by hand. Each
    realm sets cookies of the same names under its own path, so the jar keys them by path, as a browser does: a
    federated sign-in goes through two realms."""

    def __init__(self) -> None:
        self._http = httpx.Client(timeout=10, follow_redirects=False)
        self._cookies: dict[tuple[str, str], str] = {}  # (path, name) → value

    def __enter__(self) -> Browser:
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        here = urlparse(url).path
        cookie = "; ".join(
            f"{name}={value}" for (path, name), value in self._cookies.items() if here.startswith(path.rstrip("/"))
        )
        response = self._http.request(method, url, headers={"Cookie": cookie}, **kwargs)
        for header in response.headers.get_list("set-cookie"):
            name, _, rest = header.partition("=")
            value = rest.split(";", 1)[0]
            path = re.search(r";\s*path=([^;]+)", header, re.IGNORECASE)
            key = (path.group(1).strip() if path else "/", name)
            if value and "max-age=0" not in header.lower() and "1970" not in header:  # deleted: past expiry
                self._cookies[key] = value
            else:
                self._cookies.pop(key, None)
        return response

    def sign_in(
        self,
        user: User,
        *,
        scope: str = "openid",
        choose: str | None = None,
        client_id: str = WEB_CLIENT,
        set_up_otp: bool = False,
        otp_secret: str | None = None,
        answer_otp: bool = True,
        parameters: dict[str, str] | None = None,
    ) -> LoginResult:
        """Sign in as a browser does: authorization request with PKCE, then the pages Keycloak shows, then the
        code exchange. A password form gets the user's password; an organization selection page gets `choose`
        (or ends the login when it is None); with `set_up_otp` an OTP setup page is completed; an OTP form is
        answered with `otp_secret`, else the user's own, unless `answer_otp` is false. A WebAuthn page ends the
        login: these tests hold no authenticator. `parameters` adds to the authorization request (`prompt`,
        `max_age`, `kc_idp_hint`)."""
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        answer = self._send(
            "GET",
            f"{ISSUER}/protocol/openid-connect/auth",
            params={
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": REDIRECT,
                "scope": scope,
                "state": secrets.token_urlsafe(8),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                **(parameters or {}),
            },
        )
        walked = self._walk(
            answer,
            user,
            choose=choose,
            set_up_otp=set_up_otp,
            otp_secret=(otp_secret or user.otp_secret) if answer_otp else None,
        )
        answer = walked.answer
        location = answer.headers.get("location", "")
        if answer.status_code != 302 or not location.startswith(REDIRECT):
            return LoginResult(None, answer.text, walked.set_up, walked.asked_password, walked.offered)
        code = parse_qs(urlparse(location).query)["code"][0]
        tokens = self._http.post(
            f"{ISSUER}/protocol/openid-connect/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        ).raise_for_status()
        return LoginResult(tokens.json(), "", walked.set_up, walked.asked_password, walked.offered)

    def ask_for_password_reset(self, user: User) -> str:
        """Follow the login page's "Forgot password" link and give the username. The page Keycloak shows."""
        challenge = base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode()
        page = self._send(
            "GET",
            f"{ISSUER}/protocol/openid-connect/auth",
            params={
                "client_id": WEB_CLIENT,
                "response_type": "code",
                "redirect_uri": REDIRECT,
                "scope": "openid",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        link = _RESET_LINK.search(page.text)
        assert link, "the login page offers no password reset"
        form = self._send("GET", KEYCLOAK + html.unescape(link.group(1)))
        action = _ANY_FORM_ACTION.search(form.text)
        assert action, "no reset form"
        return self._send("POST", html.unescape(action.group(1)), data={"username": user.username}).text

    def follow_mail_link(
        self, link: str, user: User, *, new_password: str | None = None, answer_otp: bool = True
    ) -> str:
        """Open a link from Keycloak's mail and go through the pages it leads to: an OTP form gets the user's code
        (unless `answer_otp` is false), a new-password form gets `new_password`. The last page."""
        walked = self._walk(
            self._send("GET", link),
            user,
            otp_secret=user.otp_secret if answer_otp else None,
            new_password=new_password,
        )
        return walked.answer.text

    def follow_access_link(self, link: str, *, new_password: str) -> str:
        """Open an invitation's link: go on from the page that says what it will do, and set the password it asks for.
        The last page."""
        nobody = User("", "", "", None)
        page = self._send("GET", link)
        onward = _ACTION_TOKEN.search(page.text)
        answer = self._send("GET", html.unescape(onward.group(1))) if onward else page
        return self._walk(answer, nobody, new_password=new_password).answer.text

    def _walk(
        self,
        answer: httpx.Response,
        user: User,
        *,
        choose: str | None = None,
        set_up_otp: bool = False,
        otp_secret: str | None = None,
        new_password: str | None = None,
    ) -> _Walk:
        set_up: str | None = None
        asked_password = False
        offered: tuple[str, ...] = ()
        for _ in range(12):
            location = answer.headers.get("location", "")
            if answer.status_code in (302, 303) and location.startswith(KEYCLOAK):  # a required action, a broker hop
                answer = self._send("GET", location)
                continue
            form = _ANY_FORM_ACTION.search(answer.text) if answer.status_code == 200 else None
            if form is None:
                break
            action = html.unescape(form.group(1))
            if saml := _SAML_FIELD.findall(answer.text):  # a page that posts itself to the other side
                answer = self._send("POST", action, data={name: html.unescape(value) for name, value in saml})
                continue
            secret_match = _TOTP_SECRET.search(answer.text)
            fields: dict[str, str]
            if 'name="password-new"' in answer.text and new_password is not None:
                fields = {"password-new": new_password, "password-confirm": new_password}
            elif 'name="password"' in answer.text and not asked_password:
                asked_password = True
                login = _FORM_ACTION.search(answer.text)
                assert login, "no login form"
                action = html.unescape(login.group(1) or login.group(2))
                fields = {"username": user.username, "password": user.password, "credentialId": ""}
            elif _ORGANIZATION_CHOICE.search(answer.text):
                offered = tuple(html.unescape(alias) for alias in _ORGANIZATION_CHOICE.findall(answer.text))
                if choose is None:
                    break
                fields = {"kc.org": choose}
            elif secret_match and set_up_otp:
                set_up = html.unescape(secret_match.group(1) or secret_match.group(2))
                fields = {"totp": totp(set_up), "totpSecret": set_up, "userLabel": "synthetic", "mode": "manual"}
            elif not secret_match and otp_secret and 'name="otp"' in answer.text:
                fields = {"otp": fresh_totp(otp_secret)}
            else:
                break
            answer = self._send("POST", action, data=fields)
        return _Walk(answer, set_up, asked_password, offered)


@dataclass(frozen=True)
class _Walk:
    answer: httpx.Response
    set_up: str | None
    asked_password: bool
    offered: tuple[str, ...]


def asks_for_security_key(page: str) -> bool:
    """Keycloak's WebAuthn sign-in page: the form that posts the authenticator's assertion."""
    return 'name="authenticatorData"' in page


def asks_for_otp(page: str) -> bool:
    return 'name="otp"' in page and 'name="totpSecret"' not in page


def asks_to_set_up_otp(page: str) -> bool:
    return 'name="totpSecret"' in page


class Mailbox:
    """The local Mailpit, through its API: the SMTP sink of the realm's mail."""

    def __init__(self) -> None:
        self._http = httpx.Client(base_url=f"{MAILPIT}/api/v1", timeout=5)

    def close(self) -> None:
        self._http.close()

    def newest(self, address: str) -> dict[str, Any]:
        """The newest mail to the address, with its `Subject`, `Text` and `HTML`."""
        found = self._http.get("/search", params={"query": f"to:{address}", "limit": "1"}).raise_for_status().json()
        return dict(self._http.get(f"/message/{found['messages'][0]['ID']}").raise_for_status().json())

    def link_to(self, address: str, *, after: int = 0, wait: float = 15) -> str:
        """The first Keycloak link of the newest mail to the address, once more than `after` mails have come."""
        deadline = time.monotonic() + wait
        while True:
            found = self._http.get("/search", params={"query": f"to:{address}", "limit": str(after + 1)})
            messages = found.raise_for_status().json()["messages"]
            if len(messages) > after:
                text = self._http.get(f"/message/{messages[0]['ID']}").raise_for_status().json()["Text"]
                link = re.search(rf"{re.escape(KEYCLOAK)}/realms/{REALM}/login-actions/\S+", text)
                assert link, "the mail holds no Keycloak link"
                return html.unescape(link.group(0))
            if time.monotonic() > deadline:
                raise AssertionError(f"no mail to {address}")
            time.sleep(0.5)


def browser_login(
    user: User,
    *,
    client_id: str = WEB_CLIENT,
    set_up_otp: bool = False,
    otp_secret: str | None = None,
    answer_otp: bool = True,
) -> LoginResult:
    """A sign-in in a new browser (no SSO session), with the default scopes."""
    with Browser() as browser:
        return browser.sign_in(
            user, client_id=client_id, set_up_otp=set_up_otp, otp_secret=otp_secret, answer_otp=answer_otp
        )
