"""What each role may do: the permission matrix of 08-multi-tenancy-and-security §3.

Roles are the client roles of `horizon-api` that an access token carries (infra/keycloak/horizon-realm.json).
Every `/v1` route needs one permission (`horizon.core.http.permissions.require_permission`), and a caller holds
the permissions of all their roles. `permissions_for` is the one way to get them, so the API, the workers and
`GET /v1/me` all read the same matrix. Data scopes and stage-based narrowing (08 §3) come later, on top of it.

A test keeps `MATRIX` equal to the table in 08 §3, and `ROLES` equal to the realm's roles.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Literal, get_args

TENANT_ADMIN = "tenant-admin"
PLANNING_ADMIN = "planning-admin"
DEMAND_PLANNER = "demand-planner"
SUPPLY_PLANNER = "supply-planner"
CONTRIBUTOR = "contributor"
APPROVER = "approver"
VIEWER = "viewer"
# A role as requests name it: the same roles as `MATRIX`, checked at import.
Role = Literal[
    "tenant-admin", "planning-admin", "demand-planner", "supply-planner", "contributor", "approver", "viewer"
]


class Permission(StrEnum):
    """`<what>.<verb>`. Stable: the web app and API clients read them from `GET /v1/me`."""

    # Tenant administration
    USERS_MANAGE = "users.manage"
    SSO_MANAGE = "sso.manage"
    CONNECTORS_MANAGE = "connectors.manage"
    BILLING_MANAGE = "billing.manage"
    AUDIT_READ = "audit.read"
    USAGE_READ = "usage.read"
    FEATURE_FLAGS_MANAGE = "feature_flags.manage"
    # Data
    DATA_READ = "data.read"
    DATA_INGEST = "data.ingest"
    DATA_QUALITY_CONFIGURE = "data_quality.configure"
    # Planning configuration
    HIERARCHIES_CONFIGURE = "hierarchies.configure"
    FORECAST_CONFIGS_CONFIGURE = "forecast_configs.configure"
    FORECAST_SCHEDULES_MANAGE = "forecast_schedules.manage"
    SOP_TEMPLATES_CONFIGURE = "sop_templates.configure"
    PLANNING_POLICIES_CONFIGURE = "planning_policies.configure"
    # Demand
    OVERRIDES_EDIT = "overrides.edit"
    CONSENSUS_EDIT = "consensus.edit"
    EVENTS_MANAGE = "events.manage"
    # Supply
    INVENTORY_POLICIES_MANAGE = "inventory_policies.manage"
    RECOMMENDATIONS_MANAGE = "recommendations.manage"
    # Contribution
    INPUT_MEASURES_EDIT = "input_measures.edit"
    COMMENTS_WRITE = "comments.write"
    # Approval
    STAGES_APPROVE = "stages.approve"
    PLANS_PUBLISH = "plans.publish"


P = Permission
MATRIX: Mapping[str, frozenset[Permission]] = MappingProxyType(
    {
        TENANT_ADMIN: frozenset(
            {
                P.USERS_MANAGE,
                P.SSO_MANAGE,
                P.CONNECTORS_MANAGE,
                P.BILLING_MANAGE,
                P.AUDIT_READ,
                P.USAGE_READ,
                P.FEATURE_FLAGS_MANAGE,
                P.FORECAST_SCHEDULES_MANAGE,
                P.DATA_QUALITY_CONFIGURE,
                P.DATA_INGEST,
                P.DATA_READ,
            }
        ),
        PLANNING_ADMIN: frozenset(
            {
                P.HIERARCHIES_CONFIGURE,
                P.FORECAST_CONFIGS_CONFIGURE,
                P.SOP_TEMPLATES_CONFIGURE,
                P.PLANNING_POLICIES_CONFIGURE,
                P.FORECAST_SCHEDULES_MANAGE,
                P.EVENTS_MANAGE,
                P.DATA_INGEST,
                P.DATA_READ,
            }
        ),
        DEMAND_PLANNER: frozenset({P.OVERRIDES_EDIT, P.CONSENSUS_EDIT, P.EVENTS_MANAGE, P.DATA_READ}),
        SUPPLY_PLANNER: frozenset({P.INVENTORY_POLICIES_MANAGE, P.RECOMMENDATIONS_MANAGE, P.DATA_READ}),
        CONTRIBUTOR: frozenset({P.INPUT_MEASURES_EDIT, P.COMMENTS_WRITE, P.DATA_READ}),
        APPROVER: frozenset({P.STAGES_APPROVE, P.PLANS_PUBLISH, P.DATA_READ}),
        VIEWER: frozenset({P.DATA_READ}),
    }
)
# Every role of the realm; a test keeps the two equal.
ROLES: frozenset[str] = frozenset(MATRIX)
if ROLES != frozenset(get_args(Role)):
    raise RuntimeError("Role and MATRIX name different roles")


def permissions_for(roles: Iterable[str]) -> frozenset[Permission]:
    """Every permission that any of `roles` grants. A role the matrix does not know grants nothing."""
    return frozenset().union(*(MATRIX.get(role, frozenset()) for role in roles))
