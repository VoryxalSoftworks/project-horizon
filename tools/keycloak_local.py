"""Prepare the Keycloak of the local stack: `make up` runs it, and so do the integration tests.

- The realm `horizon` of infra/keycloak/horizon-realm.json, imported when it is missing. Compose imports it on
  start; CI's service container starts before the checkout, so this imports it there, with its `${NAME:default}`
  placeholders (the SMTP settings) resolved from the environment as Keycloak's own import does.
  An existing realm is not brought up to date, except for `registrationEmailAsUsername` (#465) and what customer
  SSO needs (#37): one imported before the fine-grained admin permissions (#307) is
  refused, since `horizon-provisioner` reaches too much there and the admin API cannot set all of them.
- The realm `horizon-platform` of infra/keycloak/horizon-platform-realm.json, imported when it is missing. Its address
  is http://localhost:8080, for this realm alone: a browser takes no security key from a page at an IP address (#548).
- The realm `horizon-suppliers` of infra/keycloak/horizon-suppliers-realm.json (#145), imported when it is missing, with
  the local secret of its client `horizon-supplier-accounts`.
- The local secrets of the realm's confidential clients, `horizon-provisioner` and `horizon-members`.

The realm file (infra/keycloak/horizon-realm.json) declares the clients without a secret, as every environment sets
its own. Locally the secrets are the synthetic `keycloak_provisioner_secret` and `keycloak_members_secret` of
horizon.core.settings, set here as the bootstrap admin of compose (`HORIZON_KC_ADMIN`, `HORIZON_KC_ADMIN_PASSWORD`, default admin/admin).

Idempotent. Only for a Keycloak on this machine: it refuses any other issuer.

    uv run --project backend tools/keycloak_local.py
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

import httpx
from horizon.core.settings import Settings, load_settings

REALMS = Path(__file__).resolve().parents[1] / "infra/keycloak"
REALM_FILE = REALMS / "horizon-realm.json"
PLATFORM_REALM = "horizon-platform"  # the platform admins' (ADR-0031): no secrets, so nothing but the import
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
_PLACEHOLDER = re.compile(r"\$\{([A-Z0-9_]+)(?::([^}]*))?\}")


def realm_file(path: Path = REALM_FILE) -> dict[str, Any]:
    """The realm file as Keycloak's `--import-realm` reads it: each `${NAME:default}` is the environment's NAME, else
    the default. The admin API imports what it is sent, so a realm made through it needs them resolved here."""
    text = path.read_text(encoding="utf-8")
    return dict(
        json.loads(
            _PLACEHOLDER.sub(
                lambda found: os.environ.get(found.group(1), found.group(2) or ""), text
            )
        )
    )


def bootstrap(settings: Settings, *, timeout: float = 30) -> None:
    """Import the realm when it is missing and make the clients' secrets the local settings' ones. Raises
    `ValueError` for a remote Keycloak, unset settings or an outdated realm, and `httpx.HTTPError` when Keycloak
    refuses."""
    issuer = settings.oidc_issuer
    secrets = {
        settings.keycloak_provisioner_client_id: settings.keycloak_provisioner_secret,
        settings.keycloak_members_client_id: settings.keycloak_members_secret,
    }
    if issuer is None or None in secrets.values():
        raise ValueError(
            "set HORIZON_OIDC_ISSUER, HORIZON_KEYCLOAK_PROVISIONER_SECRET and HORIZON_KEYCLOAK_MEMBERS_SECRET"
        )
    if urlsplit(issuer).hostname not in _LOOPBACK:
        raise ValueError("only a Keycloak on this machine")
    base, _, realm = issuer.rstrip("/").rpartition("/realms/")
    with httpx.Client(base_url=base, timeout=timeout) as http:
        token = http.post(
            "/realms/master/protocol/openid-connect/token",
            data={
                "client_id": "admin-cli",
                "grant_type": "password",
                "username": os.environ.get("HORIZON_KC_ADMIN", "admin"),
                "password": os.environ.get("HORIZON_KC_ADMIN_PASSWORD", "admin"),
            },
        ).raise_for_status()
        http.headers["Authorization"] = f"Bearer {token.json()['access_token']}"
        admin = f"/admin/realms/{realm}"
        found = http.get(admin)
        if found.status_code == 404:
            http.post("/admin/realms", json=realm_file()).raise_for_status()
        elif not found.raise_for_status().json().get("adminPermissionsEnabled"):
            raise ValueError(
                f"the local realm {realm} is older than its file: delete it in the admin console ({base}/admin, "
                "Realm settings > Action > Delete) and run this again, or run `make reset`"
            )
        elif not found.json().get("registrationEmailAsUsername"):
            http.put(
                admin, json={"registrationEmailAsUsername": True}
            ).raise_for_status()
        if found.status_code != 404:
            _allow_sso(http, admin, settings.keycloak_members_client_id)
        platform = http.get(f"/admin/realms/{PLATFORM_REALM}")
        if platform.status_code == 404:
            body = realm_file(REALMS / "horizon-platform-realm.json")
            http.post("/admin/realms", json=body).raise_for_status()
        else:
            platform.raise_for_status()
        if settings.platform_oidc_issuer is not None:
            name = urlsplit(settings.platform_oidc_issuer).hostname
            _address_platform(http, urlsplit(base), name)
        for client_id, secret in secrets.items():
            assert secret is not None
            _set_secret(http, admin, client_id, secret.get_secret_value())
        _suppliers(http, settings)


def _suppliers(http: httpx.Client, settings: Settings) -> None:
    """The realm of suppliers' people, and the secret of the client that makes their accounts."""
    issuer, secret = (
        settings.supplier_oidc_issuer,
        settings.keycloak_supplier_accounts_secret,
    )
    if issuer is None or secret is None:
        return
    admin = f"/admin/realms/{issuer.rstrip('/').rpartition('/realms/')[2]}"
    found = http.get(admin)
    if found.status_code == 404:
        body = realm_file(REALMS / "horizon-suppliers-realm.json")
        http.post("/admin/realms", json=body).raise_for_status()
    else:
        found.raise_for_status()
    client_id = settings.keycloak_supplier_accounts_client_id
    _set_secret(http, admin, client_id, secret.get_secret_value())


def _set_secret(http: httpx.Client, admin: str, client_id: str, secret: str) -> None:
    client = _client(http, admin, client_id)
    if client is None:
        raise ValueError(f"the realm has no client {client_id}: re-import it")
    if client.get("secret") != secret:
        client["secret"] = secret
        http.put(f"{admin}/clients/{client['id']}", json=client).raise_for_status()


def _address_platform(
    http: httpx.Client, server: SplitResult, name: str | None
) -> None:
    """Make the platform realm's pages and tokens name this Keycloak as `name`. The other realms keep its address."""
    if name not in _LOOPBACK:
        raise ValueError("only a Keycloak on this machine")
    address = f"{server.scheme}://{name}" + (f":{server.port}" if server.port else "")
    path = f"/admin/realms/{PLATFORM_REALM}"
    attributes = http.get(path).raise_for_status().json().get("attributes", {})
    if attributes.get("frontendUrl") != address:
        # Keycloak removes the attributes that an update leaves out.
        update = {"attributes": {**attributes, "frontendUrl": address}}
        http.put(path, json=update).raise_for_status()


def _allow_sso(http: httpx.Client, admin: str, client_id: str) -> None:
    """Give a realm imported before customer SSO (#37) what the file has now, keeping its data: the role that lets the
    identity worker connect tenants' providers, and a first sign-in that lets nobody name their own address."""
    members, management = (
        _client(http, admin, each) for each in (client_id, "realm-management")
    )
    if members is None or management is None:
        return  # refused below
    role = f"{admin}/clients/{management['id']}/roles/manage-identity-providers"
    roles = [http.get(role).raise_for_status().json()]
    account = http.get(f"{admin}/clients/{members['id']}/service-account-user")
    user = account.raise_for_status().json()["id"]
    for owner in (
        f"users/{user}/role-mappings",
        f"clients/{members['id']}/scope-mappings",
    ):
        path = f"{admin}/{owner}/clients/{management['id']}"
        http.post(path, json=roles).raise_for_status()
    # Nobody edits their own address: an admin, or an operator's `user-correct`, does.
    profile = http.get(f"{admin}/users/profile").raise_for_status().json()
    for attribute in profile["attributes"]:
        if attribute["name"] in ("username", "email"):
            attribute["permissions"]["edit"] = ["admin"]
    http.put(f"{admin}/users/profile", json=profile).raise_for_status()
    flow = f"{admin}/authentication/flows/horizon%20first%20broker%20login/executions"
    for step in http.get(flow).raise_for_status().json():
        if step.get("providerId") != "idp-review-profile":
            continue
        path = f"{admin}/authentication/config/{step['authenticationConfig']}"
        config = http.get(path).raise_for_status().json()
        config["config"]["update.profile.on.first.login"] = "off"
        http.put(path, json=config).raise_for_status()


def _client(http: httpx.Client, admin: str, client_id: str) -> dict[str, Any] | None:
    found = (
        http.get(f"{admin}/clients", params={"clientId": client_id})
        .raise_for_status()
        .json()
    )
    return dict(found[0]) if found else None


def main() -> int:
    try:
        bootstrap(load_settings())
    except (ValueError, httpx.HTTPError) as error:
        print(f"keycloak: {error}", file=sys.stderr)
        return 1
    print("keycloak: the realm and its clients' local secrets are ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
