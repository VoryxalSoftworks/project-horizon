"""Role checks of `/v1` routes: the client roles of `horizon-api` an access token carries (08 §3).

A stand-in until the identity module's policy engine (roles, data scopes and stages) exists: a route names the
roles that may call it, and any other caller gets `403 forbidden`. A token with no role of the API may call
nothing.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from horizon.core.http.errors import Forbidden, raises
from horizon.core.http.identity import Identity

TENANT_ADMIN = "tenant-admin"
PLANNING_ADMIN = "planning-admin"
DEMAND_PLANNER = "demand-planner"
SUPPLY_PLANNER = "supply-planner"
CONTRIBUTOR = "contributor"
APPROVER = "approver"
VIEWER = "viewer"
# Every role of the realm (infra/keycloak/horizon-realm.json); a test keeps the two equal.
ROLES = frozenset({TENANT_ADMIN, PLANNING_ADMIN, DEMAND_PLANNER, SUPPLY_PLANNER, CONTRIBUTOR, APPROVER, VIEWER})


def require_roles(*allowed: str, action: str) -> Callable[[Identity], Awaitable[None]]:
    """A dependency that lets callers with any of `allowed` through; `action` names what is refused."""
    unknown = set(allowed) - ROLES
    if not allowed or unknown:
        raise ValueError(f"require_roles needs roles of the realm, not {sorted(unknown)}")
    permitted = frozenset(allowed)

    @raises(Forbidden)
    async def check(identity: Identity) -> None:
        if not identity.roles & permitted:
            raise Forbidden(f"your roles do not allow you to {action}")

    return check


def require_any_role(*, action: str) -> Callable[[Identity], Awaitable[None]]:
    """Any role of the API: a member of the tenant, whatever it does."""
    return require_roles(*sorted(ROLES), action=action)
