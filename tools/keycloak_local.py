"""Prepare the Keycloak of the local stack: `make up` runs it, and so do the integration tests.

- The realm `horizon` of infra/keycloak/horizon-realm.json, imported when it is missing. Compose imports it on
  start; CI's service container starts before the checkout, so this imports it there.
- The local secrets of the realm's confidential clients `horizon-provisioner` and `horizon-admin`.

The realm file (infra/keycloak/horizon-realm.json) declares the clients without secrets, as every environment
sets its own. Locally they are the synthetic `keycloak_provisioner_secret` and `keycloak_admin_client_secret` of
horizon.core.settings, set here as the bootstrap admin of compose (`HORIZON_KC_ADMIN`, `HORIZON_KC_ADMIN_PASSWORD`, default admin/admin).

Idempotent. Only for a Keycloak on this machine: it refuses any other issuer.

    uv run --project backend tools/keycloak_local.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from horizon.core.settings import Settings, load_settings

REALM_FILE = Path(__file__).resolve().parents[1] / "infra/keycloak/horizon-realm.json"
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def bootstrap(settings: Settings, *, timeout: float = 30) -> None:
    """Import the realm when it is missing, and make the confidential clients' secrets the local settings' ones.
    Raises `ValueError` for a remote Keycloak or unset settings, and `httpx.HTTPError` when Keycloak refuses."""
    issuer = settings.oidc_issuer
    provisioner, admin = settings.keycloak_provisioner_secret, settings.keycloak_admin_client_secret
    if issuer is None or provisioner is None or admin is None:
        raise ValueError(
            "set HORIZON_OIDC_ISSUER, HORIZON_KEYCLOAK_PROVISIONER_SECRET and HORIZON_KEYCLOAK_ADMIN_CLIENT_SECRET"
        )
    secrets = {
        settings.keycloak_provisioner_client_id: provisioner.get_secret_value(),
        settings.keycloak_admin_client_id: admin.get_secret_value(),
    }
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
        headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
        if http.get(f"/admin/realms/{realm}", headers=headers).status_code == 404:
            realm_file = json.loads(REALM_FILE.read_text(encoding="utf-8"))
            http.post("/admin/realms", json=realm_file, headers=headers).raise_for_status()
        for client_id, secret in secrets.items():
            _set_secret(http, f"/admin/realms/{realm}/clients", headers, client_id, secret)


def _set_secret(http: httpx.Client, clients: str, headers: dict[str, str], client_id: str, secret: str) -> None:
    found = http.get(clients, params={"clientId": client_id}, headers=headers).raise_for_status().json()
    if not found:
        raise ValueError(f"the realm has no client {client_id}: re-import it")
    client = found[0]
    if client.get("secret") != secret:
        client["secret"] = secret
        http.put(f"{clients}/{client['id']}", json=client, headers=headers).raise_for_status()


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
