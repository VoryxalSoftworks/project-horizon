"""Give the realm's `horizon-admin` client the synthetic secret of the local defaults, so the local API can use
the realm's admin API (horizon.core.keycloak_admin): `make up` runs it, and so do the integration tests.

The realm file holds no secret: Keycloak makes one for the client on import. Locally the API expects
`HORIZON_KEYCLOAK_ADMIN_CLIENT_SECRET` from horizon.core.settings, so this sets that one, as the bootstrap admin
of the local stack. Idempotent. Only for a Keycloak on this machine: it refuses any other issuer.

    uv run --project backend tools/keycloak_local.py
"""

from __future__ import annotations

import sys
from urllib.parse import urlsplit

import httpx
from horizon.core.settings import Settings, load_settings

ADMIN = (
    "admin",
    "admin",
)  # KC_BOOTSTRAP_ADMIN_* defaults of infra/docker/compose.yaml, never used elsewhere
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def configure(settings: Settings, admin: tuple[str, str] = ADMIN) -> None:
    """Set the local secret on `horizon-admin`. Raises when the realm has no such client: it predates the client,
    so delete the realm and restart Keycloak (docs/03-engineering/development-workflow.md)."""
    issuer, secret = settings.oidc_issuer, settings.keycloak_admin_client_secret
    if issuer is None or secret is None:
        raise SystemExit("no OIDC issuer or admin client secret configured")
    if urlsplit(issuer).hostname not in _LOOPBACK:
        raise SystemExit("keycloak_local configures only a Keycloak on this machine")
    base, _, realm = issuer.rpartition("/realms/")
    token = httpx.post(
        f"{base}/realms/master/protocol/openid-connect/token",
        data={
            "client_id": "admin-cli",
            "grant_type": "password",
            "username": admin[0],
            "password": admin[1],
        },
        timeout=10,
    ).raise_for_status()
    headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
    with httpx.Client(
        base_url=f"{base}/admin/realms/{realm}", headers=headers, timeout=10
    ) as http:
        found = (
            http.get("/clients", params={"clientId": settings.keycloak_admin_client_id})
            .raise_for_status()
            .json()
        )
        if len(found) != 1:
            raise SystemExit(
                f"the realm {realm} has no client {settings.keycloak_admin_client_id}: delete the realm and restart "
                "Keycloak, which imports infra/keycloak/horizon-realm.json again"
            )
        client = found[
            0
        ]  # the admin API masks the secret it returns, so it is set every time
        client["secret"] = secret.get_secret_value()
        http.put(f"/clients/{client['id']}", json=client).raise_for_status()


def main() -> int:
    settings = load_settings()
    if not settings.is_local:
        print("keycloak_local runs only in a local environment", file=sys.stderr)
        return 2
    configure(settings)
    print(f"{settings.keycloak_admin_client_id}: local secret set")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
