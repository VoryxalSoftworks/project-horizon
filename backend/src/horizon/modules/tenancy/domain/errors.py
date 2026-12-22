"""Typed errors of the tenancy module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class TenancyError(HorizonError):
    """Base of every tenancy error; subclasses set a stable `code`."""

    code = "tenancy_error"
    status = 400
    title = "Tenancy request rejected"


class InvalidSlug(TenancyError):
    """The slug is not 3 to 40 characters of lowercase letters, digits and hyphens, starting with a letter."""

    code = "invalid_slug"
    status = 422
    title = "Invalid slug"


class InvalidTenantName(TenancyError):
    """The name is empty or longer than 200 characters."""

    code = "invalid_tenant_name"
    status = 422
    title = "Invalid tenant name"


class TenantSlugTaken(TenancyError):
    """Another tenant already has this slug."""

    code = "tenant_slug_taken"
    status = 409
    title = "Slug already taken"


class FlagNotFound(TenancyError):
    """No feature flag has this key."""

    code = "flag_not_found"
    status = 404
    title = "Feature flag not found"


class FlagNotTenantChoice(TenancyError):
    """The flag is set per environment; a tenant cannot turn it on or off."""

    code = "flag_not_tenant_choice"
    status = 409
    title = "Feature flag is not a tenant choice"


class TenantNotFound(TenancyError):
    """The context's tenant does not exist."""

    code = "tenant_not_found"
    status = 404
    title = "Tenant not found"


class OrganizationConflict(TenancyError):
    """The identity provider's organization for this slug is not this tenant's: it names no tenant id, or one
    whose tenant has another slug. It is never adopted or changed; an operator resolves it."""

    code = "organization_conflict"
    status = 409
    title = "Organization conflict"


class IdentityProviderUnavailable(TenancyError):
    """The identity provider could not be reached, or failed; a retry completes the tenant."""

    code = "identity_provider_unavailable"
    status = 503
    title = "Identity provider unavailable"


class UserNotFound(TenancyError):
    """The identity provider has no user with this id."""

    code = "user_not_found"
    status = 404
    title = "User not found"


class ManagedMember(TenancyError):
    """The member came through the tenant's identity provider (a managed member): Keycloak deletes such a user when
    the membership is removed, which would end every tenant of the user. Disable them in that identity provider, and
    with `deactivate-user` here."""

    code = "managed_member"
    status = 409
    title = "Managed member"


class MemberNotFound(TenancyError):
    """The user is not a member of the tenant."""

    code = "member_not_found"
    status = 404
    title = "Member not found"


class RolesShared(TenancyError):
    """The user belongs to several organizations. Roles belong to the user, not to one organization, so a change
    would reach the user's other tenants too (08 §3)."""

    code = "roles_shared"
    status = 409
    title = "Roles shared with another tenant"


class FederatedUser(TenancyError):
    """The user signs in through a tenant's identity provider, whose second factor they use: there is none of ours to
    reset. Their identity provider resets it."""

    code = "federated_user"
    status = 409
    title = "Federated user"
