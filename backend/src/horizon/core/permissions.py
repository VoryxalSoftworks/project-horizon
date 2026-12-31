"""What each role may do: the permission matrix of 08-multi-tenancy-and-security §3.

Roles are the client roles of `horizon-api` that an access token carries (infra/keycloak/horizon-realm.json).
Every `/v1` route needs one permission (`horizon.core.http.permissions.require_permission`) or says why it needs
none. A user holds the permissions of all their roles, and `permissions_for` is the one way to get them; an API key
holds the ones it was given (ADR-0024). `RequestIdentity.permissions` answers for both;
`GET /v1/me` answers with it. Data scopes and stage-based narrowing (08 §3) come later, on top of it.

A test keeps `MATRIX` equal to the table in 08 §3, and `ROLES` equal to the realm's roles.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum
from types import MappingProxyType

TENANT_ADMIN = "tenant-admin"
PLANNING_ADMIN = "planning-admin"
DEMAND_PLANNER = "demand-planner"
SUPPLY_PLANNER = "supply-planner"
CONTRIBUTOR = "contributor"
APPROVER = "approver"
VIEWER = "viewer"


class Permission(StrEnum):
    """`<what>.<verb>`. Stable: the web app and API clients read them from `GET /v1/me`."""

    # Tenant administration
    USERS_MANAGE = "users.manage"
    API_KEYS_MANAGE = "api_keys.manage"
    SSO_MANAGE = "sso.manage"
    SUPPORT_ACCESS_MANAGE = "support_access.manage"
    CONNECTORS_MANAGE = "connectors.manage"
    BILLING_MANAGE = "billing.manage"
    AUDIT_READ = "audit.read"
    USAGE_READ = "usage.read"
    FEATURE_FLAGS_MANAGE = "feature_flags.manage"
    SCIM_PROVISION = "scim.provision"  # no role has it: only an API key made for it (ADR-0033)
    # People from outside the company (ADR-0036)
    SUPPLIERS_MANAGE = "suppliers.manage"  # who the suppliers are, and who may come in for them
    # Data
    DATA_READ = "data.read"
    DATA_INGEST = "data.ingest"
    DATA_QUALITY_CONFIGURE = "data_quality.configure"
    # Planning configuration
    HIERARCHIES_CONFIGURE = "hierarchies.configure"
    FORECAST_CONFIGS_CONFIGURE = "forecast_configs.configure"
    FORECAST_RUNS_START = "forecast_runs.start"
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
    SUPPLIER_SHARES_MANAGE = "supplier_shares.manage"  # what a supplier sees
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
                P.API_KEYS_MANAGE,
                P.SSO_MANAGE,
                P.SUPPORT_ACCESS_MANAGE,
                P.SUPPLIERS_MANAGE,
                P.CONNECTORS_MANAGE,
                P.BILLING_MANAGE,
                P.AUDIT_READ,
                P.USAGE_READ,
                P.FEATURE_FLAGS_MANAGE,
                P.FORECAST_RUNS_START,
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
                P.FORECAST_RUNS_START,
                P.FORECAST_SCHEDULES_MANAGE,
                P.EVENTS_MANAGE,
                P.COMMENTS_WRITE,
                P.DATA_INGEST,
                P.DATA_READ,
            }
        ),
        DEMAND_PLANNER: frozenset({P.OVERRIDES_EDIT, P.CONSENSUS_EDIT, P.EVENTS_MANAGE, P.COMMENTS_WRITE, P.DATA_READ}),
        SUPPLY_PLANNER: frozenset(
            {
                P.INVENTORY_POLICIES_MANAGE,
                P.RECOMMENDATIONS_MANAGE,
                P.SUPPLIER_SHARES_MANAGE,
                P.COMMENTS_WRITE,
                P.DATA_READ,
            }
        ),
        CONTRIBUTOR: frozenset({P.INPUT_MEASURES_EDIT, P.COMMENTS_WRITE, P.DATA_READ}),
        APPROVER: frozenset({P.STAGES_APPROVE, P.PLANS_PUBLISH, P.COMMENTS_WRITE, P.DATA_READ}),
        VIEWER: frozenset({P.DATA_READ}),
    }
)
# Every role of the realm; a test keeps the two equal.
ROLES: frozenset[str] = frozenset(MATRIX)


def permissions_for(roles: Iterable[str]) -> frozenset[Permission]:
    """Every permission that any of `roles` grants. A role the matrix does not know grants nothing."""
    return frozenset().union(*(MATRIX.get(role, frozenset()) for role in roles))
