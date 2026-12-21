"""Public interface of the tenancy module: service functions and DTOs.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`, except `create_tenant`: the tenant it creates has none yet. It also
makes the tenant's organization in the identity provider through an `OrganizationDirectory`: `KeycloakOrganizations`
deployed, and a test double in tests.
It is the admin interface for now: the operator command `python -m horizon.entrypoints.admin create-tenant`
calls it, and the HTTP endpoint comes with authentication.
"""

from horizon.modules.tenancy.application.organizations import (
    IdentityProviderRefused,
    Organization,
    OrganizationDirectory,
    OrganizationExists,
)
from horizon.modules.tenancy.application.tenants import create_tenant, get_tenant
from horizon.modules.tenancy.domain.errors import (
    IdentityProviderUnavailable,
    InvalidSlug,
    InvalidTenantName,
    OrganizationConflict,
    TenancyError,
    TenantNotFound,
    TenantSlugTaken,
)
from horizon.modules.tenancy.domain.tenant import Tenant, TenantStatus
from horizon.modules.tenancy.infrastructure.keycloak_organizations import KeycloakOrganizations

__all__: list[str] = [
    "IdentityProviderRefused",
    "IdentityProviderUnavailable",
    "InvalidSlug",
    "InvalidTenantName",
    "KeycloakOrganizations",
    "Organization",
    "OrganizationConflict",
    "OrganizationDirectory",
    "OrganizationExists",
    "TenancyError",
    "Tenant",
    "TenantNotFound",
    "TenantSlugTaken",
    "TenantStatus",
    "create_tenant",
    "get_tenant",
]
