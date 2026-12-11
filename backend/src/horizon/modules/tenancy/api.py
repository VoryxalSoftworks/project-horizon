"""Public interface of the tenancy module: service functions and DTOs.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`, except `create_tenant`: the tenant it creates has none yet.
It is the admin interface for now: the operator command `python -m horizon.entrypoints.admin create-tenant`
calls it, and the HTTP endpoint comes with authentication.
"""

from horizon.modules.tenancy.application.tenants import create_tenant, get_tenant
from horizon.modules.tenancy.domain.errors import (
    InvalidSlug,
    InvalidTenantName,
    TenancyError,
    TenantNotFound,
    TenantSlugTaken,
)
from horizon.modules.tenancy.domain.tenant import Tenant, TenantStatus

__all__: list[str] = [
    "InvalidSlug",
    "InvalidTenantName",
    "TenancyError",
    "Tenant",
    "TenantNotFound",
    "TenantSlugTaken",
    "TenantStatus",
    "create_tenant",
    "get_tenant",
]
