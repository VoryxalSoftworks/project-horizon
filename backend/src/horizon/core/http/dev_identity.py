"""The development identity (issue #102): the caller of every request that carries no access token, so the web app
runs locally before Keycloak (M0.4). Set by `HORIZON_DEV_TENANT` (a tenant created with `horizon.entrypoints.admin`)
and `HORIZON_DEV_ROLES`.

It works only with `HORIZON_ENVIRONMENT=local`. The settings refuse it anywhere else, and `create_app` checks again
before it starts, so a copied variable can never open a deployed API. A request that carries a token is always
verified as one: the development identity never replaces a token that fails."""

from __future__ import annotations

from horizon.core.http.identity import RequestIdentity
from horizon.core.settings import ENV_PREFIX, Settings, SettingsError
from horizon.core.tenancy import TenantContext

DEV_USER = "local-developer"  # an opaque subject, as a token's would be


def dev_identity(settings: Settings) -> RequestIdentity | None:
    """The development caller, or None when it is not set. Raises outside the local environment."""
    if settings.dev_tenant is None:
        return None
    if settings.environment != "local":
        raise SettingsError(f"{ENV_PREFIX}DEV_TENANT is for HORIZON_ENVIRONMENT=local only")
    return RequestIdentity(TenantContext(settings.dev_tenant), DEV_USER, settings.dev_role_set)
