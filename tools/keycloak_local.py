"""Prepare the Keycloak of the local stack: `make up` runs it, and so do the integration tests.

- The realm `horizon` of infra/keycloak/horizon-realm.json, imported when it is missing. Compose imports it on
  start; CI's service container starts before the checkout, so this imports it there, with its `${NAME:default}`
  placeholders (the SMTP settings) resolved from the environment as Keycloak's own import does.
- What a realm imported before user invitations lacks (#77): the client `horizon-members`, the languages and the mail
  texts of the realm file. Nothing else of an existing realm is brought up to date.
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
from urllib.parse import urlsplit

import httpx

from horizon.core.settings import Settings, load_settings

REALM_FILE = Path(__file__).resolve().parents[1] / "infra/keycloak/horizon-realm.json"
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
_PLACEHOLDER = re.compile(r"\$\{([A-Z0-9_]+)(?::([^}]*))?\}")


def realm_file() -> dict[str, Any]:
    """The realm file as Keycloak's `--import-realm` reads it: each `${NAME:default}` is the environment's NAME, else
    the default. The admin API imports what it is sent, so a realm made through it needs them resolved here."""
    text = REALM_FILE.read_text(encoding="utf-8")
    return dict(
        json.loads(
            _PLACEHOLDER.sub(
                lambda found: os.environ.get(found.group(1), found.group(2) or ""), text
            )
        )
    )


def bootstrap(settings: Settings, *, timeout: float = 30) -> None:
    """Import the realm when it is missing, add what an older one lacks, and make the clients' secrets the local
    settings' ones. Raises `ValueError` for a remote Keycloak or unset settings, and `httpx.HTTPError` when Keycloak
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
        if http.get(admin).status_code == 404:
            http.post("/admin/realms", json=realm_file()).raise_for_status()
        else:
            _add_members_client(http, admin, settings.keycloak_members_client_id)
        for client_id, secret in secrets.items():
            assert secret is not None
            client = _client(http, admin, client_id)
            if client is None:
                raise ValueError(f"the realm has no client {client_id}: re-import it")
            if client.get("secret") != secret.get_secret_value():
                client["secret"] = secret.get_secret_value()
                http.put(
                    f"{admin}/clients/{client['id']}", json=client
                ).raise_for_status()


def _client(http: httpx.Client, admin: str, client_id: str) -> dict[str, Any] | None:
    found = (
        http.get(f"{admin}/clients", params={"clientId": client_id})
        .raise_for_status()
        .json()
    )
    return dict(found[0]) if found else None


def _add_members_client(http: httpx.Client, admin: str, client_id: str) -> None:
    """The realm file's languages, mail texts and members client, on a realm imported before them. Each part is
    sent again every time and changes nothing when it is there, so a run that failed in between is completed."""
    realm = realm_file()
    languages = {
        name: realm[name]
        for name in ("internationalizationEnabled", "supportedLocales", "defaultLocale")
    }
    http.put(admin, json=languages).raise_for_status()
    for locale, texts in realm["localizationTexts"].items():
        http.post(f"{admin}/localization/{locale}", json=texts).raise_for_status()
    account = next(
        user
        for user in realm["users"]
        if user.get("serviceAccountClientId") == client_id
    )
    wanted = account["clientRoles"]["realm-management"]
    management = _client(http, admin, "realm-management")
    assert management is not None, "every realm has it"
    known = (
        http.get(f"{admin}/clients/{management['id']}/roles").raise_for_status().json()
    )
    roles = [role for role in known if role["name"] in wanted]
    declared = next(
        client for client in realm["clients"] if client["clientId"] == client_id
    )
    if _client(http, admin, client_id) is None:
        http.post(f"{admin}/clients", json=declared).raise_for_status()
    made = _client(http, admin, client_id)
    assert made is not None
    client = f"{admin}/clients/{made['id']}"
    user = http.get(f"{client}/service-account-user").raise_for_status().json()["id"]
    http.post(
        f"{admin}/users/{user}/role-mappings/clients/{management['id']}", json=roles
    ).raise_for_status()
    http.post(
        f"{client}/scope-mappings/clients/{management['id']}", json=roles
    ).raise_for_status()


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
