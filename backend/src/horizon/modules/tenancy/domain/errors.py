"""Typed errors of the tenancy module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class TenancyError(HorizonError):
    """Base of every tenancy error; subclasses set a stable `code`."""

    code = "tenancy_error"


class InvalidSlug(TenancyError):
    """The slug is not 3 to 40 characters of lowercase letters, digits and hyphens, starting with a letter."""

    code = "invalid_slug"


class InvalidTenantName(TenancyError):
    """The name is empty or longer than 200 characters."""

    code = "invalid_tenant_name"


class TenantSlugTaken(TenancyError):
    """Another tenant already has this slug."""

    code = "tenant_slug_taken"


class TenantNotFound(TenancyError):
    """The context's tenant does not exist."""

    code = "tenant_not_found"
