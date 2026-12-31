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


class TenantRequestOpen(TenancyError):
    """A request for this slug, with another name, has not ended."""

    code = "tenant_request_open"
    status = 409
    title = "Slug already asked for"


class TenantRequestsFull(TenancyError):
    """As many requests for tenants wait as may."""

    code = "tenant_requests_full"
    status = 409
    title = "Too many requests waiting"


class TenantRequestNotFound(TenancyError):
    """No request for a tenant has this id: it never had, or it ended 90 days ago."""

    code = "tenant_request_not_found"
    status = 404
    title = "Request not found"


class FlagNotFound(TenancyError):
    """No feature flag has this key."""

    code = "flag_not_found"
    status = 404
    title = "Feature flag not found"


class FlagNotTenantChoice(TenancyError):
    """The flag is set per environment, or the platform decides it: the tenant cannot turn it on or off."""

    code = "flag_not_tenant_choice"
    status = 409
    title = "Feature flag is not a tenant choice"


class TenantNotFound(TenancyError):
    """The context's tenant does not exist."""

    code = "tenant_not_found"
    status = 404
    title = "Tenant not found"


class TenantSlugMismatch(TenancyError):
    """The slug typed is not the slug of the tenant named: one of the two is wrong."""

    code = "tenant_slug_mismatch"
    status = 409
    title = "Tenant and slug do not match"


class TenantNotActive(TenancyError):
    """Only an active tenant can be closed."""

    code = "tenant_not_active"
    status = 409
    title = "Tenant not active"


class ClickHouseUsersNotMade(Exception):  # noqa: N818 - a wait that ended, which no route answers
    """No worker made the tenant's ClickHouse users in time. They may still come."""


class TenantNotClosed(TenancyError):
    """The tenant was never closed: there is nothing to reopen."""

    code = "tenant_not_closed"
    status = 409
    title = "Tenant not closed"


class InvalidReference(TenancyError):
    """The reference is not the id of a request: 1 to 100 letters, digits and `. _ / # -`, no name or address."""

    code = "invalid_reference"
    status = 422
    title = "Invalid reference"


class ClosingChanged(TenancyError):
    """The tenant was closed or reopened by another command while this one ran."""

    code = "closing_changed"
    status = 409
    title = "Closing changed meanwhile"


class ErasureRefused(TenancyError):
    """The tenant may not be erased now: too early, on hold, the wrong closing, or something is in the way."""

    code = "erasure_refused"
    status = 409
    title = "Erasure refused"


class TenantErased(TenancyError):
    """The tenant is being erased, or was: nothing may be written for it."""

    code = "tenant_erased"
    status = 409
    title = "Tenant erased"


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


class MemberExists(TenancyError):
    """The address is already an active member's of this tenant: change their roles instead."""

    code = "member_exists"
    status = 409
    title = "Already a member"


class OwnMembership(TenancyError):
    """Nobody changes their own roles or removes themselves, so a lone admin cannot lock the tenant out."""

    code = "own_membership"
    status = 409
    title = "Own membership"


class LastTenantAdmin(TenancyError):
    """The change would leave the tenant without a tenant admin, and so without anyone who manages its users (#260)."""

    code = "last_tenant_admin"
    status = 409
    title = "Last tenant admin"


class InvitationNotFound(TenancyError):
    """The caller has no invitation to this tenant that can still be accepted."""

    code = "invitation_not_found"
    status = 404
    title = "Invitation not found"


class InvitationNotPossible(TenancyError):
    """This address cannot be invited. The reason stays out of the answer: it could tell that the address has an
    account in another tenant."""

    code = "invitation_not_possible"
    status = 409
    title = "Invitation not possible"


class MemberChanged(TenancyError):
    """The member's roles are no longer the ones the change was made from."""

    code = "member_changed"
    status = 409
    title = "Member changed meanwhile"


class MemberChangeNotFound(TenancyError):
    code = "member_change_not_found"
    status = 404
    title = "Member change not found"


class AccountEmailMismatch(TenancyError):
    """The e-mail given is not the one of the user named: one of the two is wrong."""

    code = "account_email_mismatch"
    status = 409
    title = "User and e-mail do not match"


class AddressTaken(TenancyError):
    """Another account, or another member of one of the user's tenants, has the address."""

    code = "address_taken"
    status = 409
    title = "Address taken"


class InvalidCorrection(TenancyError):
    """A correction names an e-mail, a first name or a last name, and each has a valid value."""

    code = "invalid_correction"
    status = 422
    title = "Invalid correction"


class MembersSyncRefused(TenancyError):
    """The comparison of the list of members with the identity provider would change too much, or read too much: a
    person must look first (docs/04-operations/members-sync.md)."""

    code = "members_sync_refused"
    status = 409
    title = "Members not compared"


class RolesFromProvider(TenancyError):
    """The member's roles come from the groups of the tenant's identity provider at each sign-in, which would undo a
    change made here (#37)."""

    code = "roles_from_provider"
    status = 409
    title = "Roles come from the identity provider"


class InvalidSsoSettings(TenancyError):
    code = "invalid_sso_settings"
    status = 422
    title = "Invalid single sign-on settings"


class SsoDomainNotFound(TenancyError):
    code = "sso_domain_not_found"
    status = 404
    title = "Domain not found"


class SsoDomainLimit(TenancyError):
    """The tenant has as many domains as it can have, or this one already."""

    code = "sso_domain_limit"
    status = 409
    title = "No further domain"


class SsoDomainInUse(TenancyError):
    """The last proven domain of a connection that is on: switch the connection off first."""

    code = "sso_domain_in_use"
    status = 409
    title = "Domain in use"


class SsoDomainTaken(TenancyError):
    """Another tenant proved the domain before."""

    code = "sso_domain_taken"
    status = 409
    title = "Domain taken"


class SsoDomainRequired(TenancyError):
    """A connection is switched on only with a proven domain."""

    code = "sso_domain_required"
    status = 409
    title = "No proven domain"


class SsoSecretRequired(TenancyError):
    """The first connection to an OIDC provider, or one to another provider, needs a client secret."""

    code = "sso_secret_required"
    status = 422
    title = "Client secret required"


class SsoProviderFixed(TenancyError):
    """People have signed in through the connection: with another provider, their accounts could not sign in again."""

    code = "sso_provider_fixed"
    status = 409
    title = "The provider cannot change"


class SsoNeedsLocalAdmin(TenancyError):
    """No tenant admin has a Horizon account of their own, who could sign in when the provider does not work."""

    code = "sso_needs_local_admin"
    status = 409
    title = "No tenant admin with a Horizon account"


class SsoUnavailable(TenancyError):
    code = "sso_unavailable"
    status = 503
    title = "Single sign-on cannot be set up now"


class ScimInvalid(TenancyError):
    """A SCIM request that cannot be done as sent. `scim_type` is the protocol's name for why (RFC 7644 §3.12)."""

    code = "scim_invalid"
    status = 400
    title = "SCIM request not valid"

    def __init__(self, detail: str, scim_type: str = "invalidValue") -> None:
        super().__init__(detail)
        self.scim_type = scim_type


class ScimUserNotFound(TenancyError):
    code = "scim_user_not_found"
    status = 404
    title = "No such user"


class ScimUserExists(TenancyError):
    """Another user of the tenant's directory has this user name or this address."""

    code = "scim_user_exists"
    status = 409
    title = "User exists"
    scim_type = "uniqueness"


class ScimGroupNotFound(TenancyError):
    code = "scim_group_not_found"
    status = 404
    title = "No such group"


class ScimGroupExists(TenancyError):
    """Another group of the tenant's directory has this `externalId`, or this name and no `externalId`."""

    code = "scim_group_exists"
    status = 409
    title = "Group exists"
    scim_type = "uniqueness"


class ScimBusy(TenancyError):
    """The identity worker is making a change of this user, or another request changes the tenant's groups or adds a
    user: those run one after the other."""

    code = "scim_busy"
    status = 503
    title = "A change of this user or group is being made"
    retry_in = 10


class SupportAccessNotFound(TenancyError):
    code = "support_access_not_found"
    status = 404
    title = "Support access not found"


class SupportAccessExists(TenancyError):
    """A platform admin has one request or open access for a tenant at a time."""

    code = "support_access_exists"
    status = 409
    title = "A support access waits or is open"


class SupportAccessWrongState(TenancyError):
    """It was answered or ended before, or its time is over."""

    code = "support_access_wrong_state"
    status = 409
    title = "The support access is in another state"


class SupportViewNotCovered(TenancyError):
    """The access is open, for an earlier and shorter list of what support may see. Nothing was read or recorded."""

    code = "support_view_not_covered"
    status = 409
    title = "Not on the list that was approved"


class SupportReadsUsed(TenancyError):
    code = "support_reads_used"
    status = 409
    title = "No reads left in this support access"
