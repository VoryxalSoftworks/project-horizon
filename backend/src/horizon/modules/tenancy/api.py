"""Public interface of the tenancy module: service functions and DTOs.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`, except `create_tenant`: the tenant it creates has none yet.
Tenant creation is the admin interface for now: the operator command
`python -m horizon.entrypoints.admin create-tenant` calls it, and the HTTP endpoint comes with authentication.
Feature flags (issue #80) are defined in `tenancy.domain.flags`; routes and worker activities ask
`flag_enabled(unit_of_work, context, key, environment, cache)`.
"""

from horizon.modules.tenancy.application.flags import feature_flags, flag_enabled, set_flag
from horizon.modules.tenancy.application.tenants import create_tenant, get_tenant
from horizon.modules.tenancy.domain.errors import (
    FlagNotFound,
    FlagNotTenantChoice,
    InvalidSlug,
    InvalidTenantName,
    TenancyError,
    TenantNotFound,
    TenantSlugTaken,
)
from horizon.modules.tenancy.domain.flags import Flag
from horizon.modules.tenancy.domain.tenant import Tenant, TenantStatus
from horizon.modules.tenancy.http.router import router

__all__: list[str] = [
    "Flag",
    "FlagNotFound",
    "FlagNotTenantChoice",
    "InvalidSlug",
    "InvalidTenantName",
    "TenancyError",
    "Tenant",
    "TenantNotFound",
    "TenantSlugTaken",
    "TenantStatus",
    "create_tenant",
    "feature_flags",
    "flag_enabled",
    "get_tenant",
    "router",
    "set_flag",
]
