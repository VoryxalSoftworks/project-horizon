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
