"""Prepare the Keycloak of the local stack: `make up` runs it, and so do the integration tests.

- The realm `horizon` of infra/keycloak/horizon-realm.json, imported when it is missing. Compose imports it on
  start; CI's service container starts before the checkout, so this imports it there, with its `${NAME:default}`
  placeholders (the SMTP settings) resolved from the environment as Keycloak's own import does.
- The local secret of the realm's confidential client `horizon-provisioner`.

The realm file (infra/keycloak/horizon-realm.json) declares the client without a secret, as every environment
sets its own. Locally the secret is the synthetic `keycloak_provisioner_secret` of horizon.core.settings, set here
as the bootstrap admin of compose (`HORIZON_KC_ADMIN`, `HORIZON_KC_ADMIN_PASSWORD`, default admin/admin).

Idempotent. Only for a Keycloak on this machine: it refuses any other issuer.

    uv run --project backend tools/keycloak_local.py
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from horizon.core.settings import Settings, load_settings

REALM_FILE = Path(__file__).resolve().parents[1] / "infra/keycloak/horizon-realm.json"
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
_PLACEHOLDER = re.compile(r"\$\{([A-Z0-9_]+)(?::([^}]*))?\}")


def realm_file() -> object:
    """The realm file as Keycloak's `--import-realm` reads it: each `${NAME:default}` is the environment's NAME, else
    the default. The admin API imports what it is sent, so a realm made through it needs them resolved here."""
    text = REALM_FILE.read_text(encoding="utf-8")
    return json.loads(_PLACEHOLDER.sub(lambda found: os.environ.get(found.group(1), found.group(2) or ""), text))


def bootstrap(settings: Settings, *, timeout: float = 30) -> None:
    """Import the realm when it is missing, and make the provisioner client's secret the local settings' one.
    Raises `ValueError` for a remote Keycloak or unset settings, and `httpx.HTTPError` when Keycloak refuses."""
    issuer, secret = settings.oidc_issuer, settings.keycloak_provisioner_secret
    if issuer is None or secret is None:
        raise ValueError("set HORIZON_OIDC_ISSUER and HORIZON_KEYCLOAK_PROVISIONER_SECRET")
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
            http.post("/admin/realms", json=realm_file(), headers=headers).raise_for_status()
        found = http.get(
            f"/admin/realms/{realm}/clients",
            params={"clientId": settings.keycloak_provisioner_client_id},
            headers=headers,
        ).raise_for_status()
        clients = found.json()
        if not clients:
            raise ValueError(f"the realm has no client {settings.keycloak_provisioner_client_id}: re-import it")
        client = clients[0]
        if client.get("secret") == secret.get_secret_value():
            return
        client["secret"] = secret.get_secret_value()
        http.put(f"/admin/realms/{realm}/clients/{client['id']}", json=client, headers=headers).raise_for_status()


def main() -> int:
    try:
        bootstrap(load_settings())
    except (ValueError, httpx.HTTPError) as error:
        print(f"keycloak: {error}", file=sys.stderr)
        return 1
    print("keycloak: the realm and the provisioner's local secret are ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
