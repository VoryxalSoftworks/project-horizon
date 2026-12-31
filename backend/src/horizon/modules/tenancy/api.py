"""Public interface of the tenancy module: service functions and DTOs.

This is the only file other modules may import (repository-structure §2, enforced by import-linter).
Every public function takes a `TenantContext`, except `create_tenant`: the tenant it creates has none yet. It also
makes the tenant's organization in the identity provider through an `OrganizationDirectory`: `KeycloakOrganizations`
deployed, and a test double in tests.
The operator command `python -m horizon.entrypoints.admin create-tenant` calls it, and so does the provisioner
(`horizon.entrypoints.provisioner`, ADR-0031), for each request that the admin console recorded with `request_tenant`:
it takes one (`take_request`) and says how it went (`settle_request`). It has the tenant's ClickHouse users made with
`have_users_made`: a `USERS_KIND` row of `core.due_work`, for which the scheduler starts `ClickHouseUsersWorkflow`
(`start_due_clickhouse_users`) on the queue of a worker that reaches ClickHouse (`clickhouse_users_activities`).
`deactivate_user` and `remove_member` end a user's access (`MemberDirectory`, the same adapter); the operator commands
`deactivate-user` and `remove-member` call them. `set_member_roles` changes a member's roles (`RoleDirectory`, the
same adapter); `set-member-roles` calls it.
`reset_second_factor` deletes a local account's second factor (`SecondFactorDirectory`, the same adapter), for the
operator command `reset-second-factor`.
Invitations and the changes a tenant admin asks for (issue #77, ADR-0023) are requested through `members_router` and
made by the identity worker: `member_activities` on `IDENTITY_TASK_QUEUE`, with a `MembersDirectory`. `sync_members`
corrects a tenant's list of members by the identity provider's (issue #511): the same worker does it every day
(`members_sync_activities`), started by the scheduler with `start_due_members_sync` for each `SYNC_KIND` row of
`core.due_work`, which `enroll_members_sync` writes; so does the operator command `members-sync`.
`close_tenant` and `reopen_tenant` (`ClosingDirectory`, the same adapter) end and restore a tenant's access for the
operator commands `tenant-close` and `tenant-reopen` (ADR-0026).
`preview_erasure` and `erase_tenant` erase a closed tenant once its waiting period is over (`ErasedStore`,
`ErasureDirectory`), for `tenant-erase-preview` and `tenant-erase`; `refuse_erased` keeps other commands from
writing for it again (ADR-0028).
`export_user`, `correct_user` and `delete_user` (`SubjectDirectory`, the same adapter) answer a user who asks for their
data, for the operator commands `user-export`, `user-correct` and `user-delete` (ADR-0027).
`hold_retention` and `release_retention` stop and resume the deletion of a tenant's old runs and plans, for the operator
command `retention-hold` (issue #463).
`count_active_members` says how many members hold a role, for the planner seats that `billing` meters (issue #319).
`read_colleagues` and `find_colleagues` are the members as other members see them, and `can` says what one may do
(issue #108); `members_who_can` is whom an event tells (issue #553).
`list_tenants` is the directory of all tenants, for the internal admin console (ADR-0031): only its database role sees
more than the bound tenant.
A tenant's sign-in through its own identity provider (issue #37, ADR-0032) is asked for through `sso_router` and made by
the same worker: `sso_activities` of an `SsoWorker`, with a `KeycloakSso`. The scheduler tells of a certificate or a
client secret that ends with `remind_of_sso`, for each `REMINDER_KIND` row: an `SSO_ENDING_TOPIC` event of the outbox,
which goes to the `active_tenant_admins` (issue #546).
A tenant's directory provisions its people over SCIM through `scim_router` (issue #134, ADR-0033). The same worker ends
and gives back their access (`scim_activities`), started by the scheduler with `start_due_scim` for a `SCIM_KIND` row.
Its groups come through `scim_groups_router` (issue #591, ADR-0035): the same worker takes the roles that are gone.
An approval of a support access (ADR-0034) for a list with numbers makes a `KEYS_KIND` row due, for which the scheduler
starts `SupportKeysWorkflow` (`start_due_support_keys`) on the queue of a worker that reaches ClickHouse
(`support_keys_activities`).
`provisioning_router` shows tenant admins how many they are and who still has access (issue #592).
Feature flags (issue #80) are defined in `tenancy.domain.flags`; routes and worker activities ask
`flag_enabled(unit_of_work, context, key, environment, cache)`. The admin console reads who decided each with
`read_flag_states`, and decides one for the tenant with `decide_flag` (issue #549).
"""

from horizon.modules.tenancy.application.certificate import (
    ERASED_RECORDS_KIND,
    Certificate,
    CertificateStore,
    certify_tenant,
    expire_erased_records,
)
from horizon.modules.tenancy.application.clickhouse_users import have_users_made
from horizon.modules.tenancy.application.closing import Closed, ClosingDirectory, close_tenant, reopen_tenant
from horizon.modules.tenancy.application.colleagues import (
    MIN_SEARCH,
    active_tenant_admins,
    can,
    find_colleagues,
    members_who_can,
    read_colleagues,
    who_can,
)
from horizon.modules.tenancy.application.company_addresses import is_company_address
from horizon.modules.tenancy.application.data_subjects import (
    Deletion,
    Export,
    SubjectDirectory,
    correct_user,
    delete_user,
    export_user,
    kept_after_deletion,
)
from horizon.modules.tenancy.application.directory import list_tenants
from horizon.modules.tenancy.application.erasure import (
    ErasedStore,
    ErasureDirectory,
    IdentityStore,
    erase_tenant,
    known_users,
    preview_erasure,
)
from horizon.modules.tenancy.application.flags import (
    decide_flag,
    feature_flags,
    flag_enabled,
    read_flag_states,
    set_flag,
)
from horizon.modules.tenancy.application.mail_contact import mail_contact
from horizon.modules.tenancy.application.member_changes import MembersDirectory
from horizon.modules.tenancy.application.member_count import count_active_members
from horizon.modules.tenancy.application.member_roles import RoleDirectory, set_member_roles
from horizon.modules.tenancy.application.members_sync import Synced, sync_members
from horizon.modules.tenancy.application.organizations import (
    Account,
    IdentityProviderRefused,
    Organization,
    OrganizationDirectory,
    OrganizationExists,
)
from horizon.modules.tenancy.application.retention_hold import hold_retention, release_retention
from horizon.modules.tenancy.application.revocation import Deactivation, MemberDirectory, deactivate_user, remove_member
from horizon.modules.tenancy.application.second_factor_reset import (
    SecondFactorDirectory,
    SecondFactorReset,
    reset_second_factor,
)
from horizon.modules.tenancy.application.sso_changes import SsoDirectory, SsoWorker
from horizon.modules.tenancy.application.sso_reminders import remind_of_sso
from horizon.modules.tenancy.application.support_access import ask as ask_for_support_access
from horizon.modules.tenancy.application.support_access import lapse as lapse_support_access
from horizon.modules.tenancy.application.support_access import (
    list_accesses_for_platform as list_support_accesses_for_platform,
)
from horizon.modules.tenancy.application.support_access import read_access as read_support_access
from horizon.modules.tenancy.application.support_access import record_read as record_support_read
from horizon.modules.tenancy.application.support_access import withdraw_or_end as end_support_access_for_platform
from horizon.modules.tenancy.application.tenant_requests import (
    LeaseLost,
    create_requested,
    forget_requests,
    get_tenant_request,
    list_tenant_requests,
    request_backlog,
    request_tenant,
    settle_request,
    take_request,
)
from horizon.modules.tenancy.application.tenants import create_tenant, get_tenant, refuse_erased, refuse_erased_in
from horizon.modules.tenancy.domain.clickhouse_users import USERS_KIND
from horizon.modules.tenancy.domain.closing import Closing
from horizon.modules.tenancy.domain.data_subjects import Correction, correction_of
from horizon.modules.tenancy.domain.erasure import Erased, Erasure, ErasurePreview
from horizon.modules.tenancy.domain.errors import (
    AccountEmailMismatch,
    AddressTaken,
    ClickHouseUsersNotMade,
    ClosingChanged,
    ErasureRefused,
    FederatedUser,
    FlagNotFound,
    FlagNotTenantChoice,
    IdentityProviderUnavailable,
    InvalidCorrection,
    InvalidReference,
    InvalidSlug,
    InvalidTenantName,
    InvitationNotPossible,
    LastTenantAdmin,
    ManagedMember,
    MemberNotFound,
    MembersSyncRefused,
    OrganizationConflict,
    RolesShared,
    SupportAccessExists,
    SupportAccessNotFound,
    SupportAccessWrongState,
    SupportReadsUsed,
    SupportViewNotCovered,
    TenancyError,
    TenantErased,
    TenantNotActive,
    TenantNotClosed,
    TenantNotFound,
    TenantRequestNotFound,
    TenantRequestOpen,
    TenantRequestsFull,
    TenantSlugMismatch,
    TenantSlugTaken,
    UserNotFound,
)
from horizon.modules.tenancy.domain.flags import DecidedBy, Flag, FlagState
from horizon.modules.tenancy.domain.members import MailContact, Member, normal_email
from horizon.modules.tenancy.domain.members_sync import SYNC_KIND
from horizon.modules.tenancy.domain.scim import SCIM_KIND
from horizon.modules.tenancy.domain.sso_reminders import REMINDER_KIND, SSO_ENDING_TOPIC
from horizon.modules.tenancy.domain.support_access import (
    KEYS_KIND,
    MAX_HOURS,
    MAX_READS,
    MAX_REASON,
    MIN_REASON,
    OPENED_TOPIC,
    REQUESTED_TOPIC,
    SUPPORT_KIND,
    EndedBy,
    SupportAccess,
    SupportAccessState,
)
from horizon.modules.tenancy.domain.tenant import Tenant, TenantStatus
from horizon.modules.tenancy.domain.tenant_requests import ATTEMPT_TIMEOUT, Backlog, Reason, RequestState, TenantRequest
from horizon.modules.tenancy.http.members import router as members_router
from horizon.modules.tenancy.http.provisioning import router as provisioning_router
from horizon.modules.tenancy.http.router import router
from horizon.modules.tenancy.http.scim import router as scim_router
from horizon.modules.tenancy.http.scim_groups import router as scim_groups_router
from horizon.modules.tenancy.http.sso import router as sso_router
from horizon.modules.tenancy.http.support_access import router as support_access_router
from horizon.modules.tenancy.infrastructure.certificates import LOCKED_FOR, Certificates
from horizon.modules.tenancy.infrastructure.dns_records import txt_records
from horizon.modules.tenancy.infrastructure.erased_stores import ClickHouseStore, LakeStore, TemporalWorkflows
from horizon.modules.tenancy.infrastructure.keycloak_organizations import KeycloakOrganizations
from horizon.modules.tenancy.infrastructure.keycloak_sso import KeycloakSso
from horizon.modules.tenancy.infrastructure.supplier_subjects import SupplierSubjects
from horizon.modules.tenancy.workflows.clickhouse_users import ClickHouseUsersWorkflow, start_due_clickhouse_users
from horizon.modules.tenancy.workflows.clickhouse_users_activities import clickhouse_users_activities
from horizon.modules.tenancy.workflows.member_activities import member_activities
from horizon.modules.tenancy.workflows.member_change import IDENTITY_TASK_QUEUE, MemberChangeWorkflow
from horizon.modules.tenancy.workflows.members_sync import MembersSyncWorkflow
from horizon.modules.tenancy.workflows.members_sync_activities import members_sync_activities
from horizon.modules.tenancy.workflows.members_sync_starter import enroll_members_sync, start_due_members_sync
from horizon.modules.tenancy.workflows.scim_apply import ScimApplyWorkflow
from horizon.modules.tenancy.workflows.scim_apply_activities import scim_activities
from horizon.modules.tenancy.workflows.scim_apply_starter import start_due_scim
from horizon.modules.tenancy.workflows.sso_activities import sso_activities
from horizon.modules.tenancy.workflows.sso_change import SsoChangeWorkflow
from horizon.modules.tenancy.workflows.support_keys import SupportKeysWorkflow, start_due_support_keys
from horizon.modules.tenancy.workflows.support_keys_activities import support_keys_activities

WORKFLOWS: list[type] = [MemberChangeWorkflow, MembersSyncWorkflow, ScimApplyWorkflow, SsoChangeWorkflow]

__all__: list[str] = [
    "USERS_KIND",
    "ClickHouseUsersNotMade",
    "ClickHouseUsersWorkflow",
    "clickhouse_users_activities",
    "have_users_made",
    "start_due_clickhouse_users",
    "ATTEMPT_TIMEOUT",
    "Account",
    "InvitationNotPossible",
    "SupplierSubjects",
    "is_company_address",
    "normal_email",
    "Backlog",
    "LeaseLost",
    "Reason",
    "RequestState",
    "TenantRequest",
    "TenantRequestNotFound",
    "TenantRequestOpen",
    "TenantRequestsFull",
    "create_requested",
    "forget_requests",
    "get_tenant_request",
    "list_tenant_requests",
    "request_backlog",
    "request_tenant",
    "settle_request",
    "take_request",
    "Certificate",
    "CertificateStore",
    "Certificates",
    "ERASED_RECORDS_KIND",
    "LOCKED_FOR",
    "certify_tenant",
    "expire_erased_records",
    "known_users",
    "AccountEmailMismatch",
    "AddressTaken",
    "ClickHouseStore",
    "Closed",
    "Closing",
    "ClosingChanged",
    "ClosingDirectory",
    "Correction",
    "Deactivation",
    "DecidedBy",
    "Deletion",
    "Erased",
    "ErasedStore",
    "Erasure",
    "ErasureDirectory",
    "ErasurePreview",
    "ErasureRefused",
    "Export",
    "FederatedUser",
    "Flag",
    "FlagNotFound",
    "FlagNotTenantChoice",
    "FlagState",
    "IDENTITY_TASK_QUEUE",
    "IdentityProviderRefused",
    "IdentityProviderUnavailable",
    "IdentityStore",
    "InvalidCorrection",
    "InvalidReference",
    "InvalidSlug",
    "InvalidTenantName",
    "KeycloakOrganizations",
    "KeycloakSso",
    "LakeStore",
    "LastTenantAdmin",
    "MIN_SEARCH",
    "MailContact",
    "ManagedMember",
    "Member",
    "MemberDirectory",
    "MemberNotFound",
    "MembersDirectory",
    "MembersSyncRefused",
    "Organization",
    "OrganizationConflict",
    "OrganizationDirectory",
    "OrganizationExists",
    "REMINDER_KIND",
    "RoleDirectory",
    "RolesShared",
    "SCIM_KIND",
    "SSO_ENDING_TOPIC",
    "SYNC_KIND",
    "SecondFactorDirectory",
    "SecondFactorReset",
    "SsoDirectory",
    "SsoWorker",
    "SubjectDirectory",
    "Synced",
    "TemporalWorkflows",
    "TenancyError",
    "Tenant",
    "TenantErased",
    "TenantNotActive",
    "TenantNotClosed",
    "TenantNotFound",
    "TenantSlugMismatch",
    "TenantSlugTaken",
    "TenantStatus",
    "UserNotFound",
    "WORKFLOWS",
    "EndedBy",
    "KEYS_KIND",
    "SupportKeysWorkflow",
    "start_due_support_keys",
    "support_keys_activities",
    "MAX_HOURS",
    "MAX_READS",
    "MAX_REASON",
    "MIN_REASON",
    "OPENED_TOPIC",
    "REQUESTED_TOPIC",
    "SUPPORT_KIND",
    "SupportAccess",
    "SupportAccessExists",
    "SupportAccessNotFound",
    "SupportAccessState",
    "SupportAccessWrongState",
    "SupportReadsUsed",
    "SupportViewNotCovered",
    "ask_for_support_access",
    "end_support_access_for_platform",
    "lapse_support_access",
    "list_support_accesses_for_platform",
    "read_support_access",
    "record_support_read",
    "support_access_router",
    "active_tenant_admins",
    "can",
    "close_tenant",
    "correct_user",
    "count_active_members",
    "correction_of",
    "create_tenant",
    "deactivate_user",
    "decide_flag",
    "delete_user",
    "enroll_members_sync",
    "erase_tenant",
    "export_user",
    "feature_flags",
    "list_tenants",
    "members_who_can",
    "find_colleagues",
    "flag_enabled",
    "get_tenant",
    "hold_retention",
    "kept_after_deletion",
    "mail_contact",
    "member_activities",
    "members_router",
    "members_sync_activities",
    "preview_erasure",
    "read_colleagues",
    "read_flag_states",
    "refuse_erased",
    "refuse_erased_in",
    "release_retention",
    "provisioning_router",
    "remind_of_sso",
    "remove_member",
    "reopen_tenant",
    "reset_second_factor",
    "router",
    "set_flag",
    "set_member_roles",
    "scim_activities",
    "scim_groups_router",
    "scim_router",
    "sso_activities",
    "sso_router",
    "start_due_members_sync",
    "start_due_scim",
    "sync_members",
    "txt_records",
    "who_can",
]
