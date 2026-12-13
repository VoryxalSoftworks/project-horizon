"""Typed errors of the identity module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


class IdentityError(HorizonError):
    """Base of every identity error; subclasses set a stable `code`."""

    code = "identity_error"
    status = 400
    title = "Identity request rejected"


class MemberNotFound(IdentityError):
    """The user is not a member of the caller's tenant, or does not exist: either way, nothing to see here."""

    code = "member_not_found"
    status = 404
    title = "Member not found"


class RolesShared(IdentityError):
    """The user belongs to several organizations. Their roles belong to the user, not to one organization, so a
    change would reach the other tenants too (08 §3); refused until roles are per organization (#193)."""

    code = "roles_shared"
    status = 409
    title = "Roles shared with another tenant"
