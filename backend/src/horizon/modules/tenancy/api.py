"""Public interface of the tenancy module: service functions and DTOs.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`, except `create_tenant`: the tenant it creates has none yet. It also
makes the tenant's organization in the identity provider through an `OrganizationDirectory`: `KeycloakOrganizations`
deployed, and a test double in tests.
It is the admin interface for now: the operator command `python -m horizon.entrypoints.admin create-tenant`
calls it, and the HTTP endpoint comes with authentication.
`deactivate_user` and `remove_member` end a user's access (`MemberDirectory`, the same adapter); the operator commands
`deactivate-user` and `remove-member` call them. `reset_second_factor` deletes a local account's second factor
(`SecondFactorDirectory`, the same adapter), for the operator command `reset-second-factor`.
"""

from horizon.modules.tenancy.application.organizations import (
    IdentityProviderRefused,
    Organization,
    OrganizationDirectory,
    OrganizationExists,
)
from horizon.modules.tenancy.application.revocation import MemberDirectory, deactivate_user, remove_member
from horizon.modules.tenancy.application.second_factor_reset import (
    SecondFactorDirectory,
    SecondFactorReset,
    reset_second_factor,
)
from horizon.modules.tenancy.application.tenants import create_tenant, get_tenant
from horizon.modules.tenancy.domain.errors import (
    FederatedUser,
    IdentityProviderUnavailable,
    InvalidSlug,
    InvalidTenantName,
    ManagedMember,
    OrganizationConflict,
    TenancyError,
    TenantNotFound,
    TenantSlugTaken,
    UserNotFound,
)
from horizon.modules.tenancy.domain.tenant import Tenant, TenantStatus
from horizon.modules.tenancy.infrastructure.keycloak_organizations import KeycloakOrganizations

__all__: list[str] = [
    "FederatedUser",
    "IdentityProviderRefused",
    "IdentityProviderUnavailable",
    "InvalidSlug",
    "InvalidTenantName",
    "KeycloakOrganizations",
    "ManagedMember",
    "MemberDirectory",
    "Organization",
    "OrganizationConflict",
    "OrganizationDirectory",
    "OrganizationExists",
    "SecondFactorDirectory",
    "SecondFactorReset",
    "TenancyError",
    "Tenant",
    "TenantNotFound",
    "TenantSlugTaken",
    "TenantStatus",
    "UserNotFound",
    "create_tenant",
    "deactivate_user",
    "get_tenant",
    "remove_member",
    "reset_second_factor",
]
