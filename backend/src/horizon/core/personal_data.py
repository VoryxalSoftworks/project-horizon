"""Where a user's personal data is in PostgreSQL, and what happens to it (08-multi-tenancy-and-security §8, ADR-0027).

`USER_DATA` names every column that can hold something about a user of the platform. The operator's data subject
commands read, clear and delete from it, so they cannot disagree with the list of what is kept. `OTHER_COLUMNS` names
every other column that can hold text, JSON, bytes or an address: a tenant's business data, codes and technical ids. A
migration test compares both with the database's catalog, so a new column fails until someone decides where it goes.

A person who appears inside a tenant's business data (a sole proprietor in a customer list, a name in the reason of an
edit) is the customer's to answer, not a user of ours: such columns are in `OTHER_COLUMNS`.

This module only names tables: `core/` imports no module, and the SQL is run by the tenancy module.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class OnDeletion(StrEnum):
    DELETE = "delete"  # the row goes
    CASCADE = "cascade"  # the row goes with the one it belongs to, by a foreign key
    CLEAR = "clear"  # the row stays without the column `clears`
    KEEP = "keep"  # it stays, for `reason`


@dataclass(frozen=True, slots=True)
class UserData:
    """What one table holds about a user.

    `match` finds the user's rows. It binds `:user` (their id), `:email` and `:ids` (their id and the ids they had as a
    member, as text[]). `exports` are the columns the export shows, the time first; empty for a place the commands do
    not read.
    """

    table: str
    holds: tuple[str, ...]
    purpose: str
    match: str
    exports: tuple[str, ...]
    on_deletion: OnDeletion
    clears: str | None = None
    reason: str = ""  # why it is kept
    kept_for: str = ""  # and how long
    also: str = ""  # what else is set where it is cleared


_BUSINESS_RECORD = "The customer's business record. Without the account and the member row, the id leads to nobody"
_RECORD_LIFE = "As long as the record"


# By the row of `tenancy.scim_users`, which goes after these.
_OF_DIRECTORY = (
    "user_id IN (SELECT s.id FROM tenancy.scim_users s WHERE s.account_id = :user OR (s.account_id IS NULL "
    "AND :email IN (s.address, s.former_address, lower(s.user_name))))"
)


def _author(
    table: str,
    column: str,
    purpose: str,
    *,
    at: str = "created_at",
    kept_for: str = _RECORD_LIFE,
    names: str = "id",
    more: tuple[str, ...] = (),
) -> UserData:
    """A record that keeps who made it. `names` is the column that says which one it is."""
    exports = (at, names, *more)
    return UserData(
        table, (column,), purpose, f"{column} = :user", exports, OnDeletion.KEEP, None, _BUSINESS_RECORD, kept_for
    )


# In the order a deletion takes them: a row that finds another one goes before it.
USER_DATA: tuple[UserData, ...] = (
    UserData(
        "tenancy.member_changes",
        ("email", "locale", "roles", "roles_before"),
        "Invitations and changes of the user's membership",
        # By the address too, for an invitation under way, but never a change of someone else's membership: a tenant's
        # list can still have an address that its owner gave up and the user has now.
        "CAST(member_id AS text) = ANY(CAST(:ids AS text[])) OR (email = :email AND NOT EXISTS ("
        "SELECT FROM tenancy.members m WHERE m.id = member_changes.member_id AND m.user_id <> :user))",
        ("created_at", "kind", "email", "roles", "roles_before", "status"),
        OnDeletion.CLEAR,
        clears="email",
    ),
    UserData(
        "tenancy.members",
        ("user_id", "email", "locale", "roles", "state"),
        "The tenant's list of members",
        "user_id = :user",
        ("created_at", "updated_at", "email", "locale", "roles", "state", "federated"),
        OnDeletion.DELETE,
    ),
    UserData(
        "tenancy.scim_group_changes",
        ("left_roles", "joined_roles", "taking"),
        "Roles to look at, since the user's groups changed at the company's directory (SCIM)",
        _OF_DIRECTORY,
        ("changed_at", "left_roles", "joined_roles"),
        OnDeletion.DELETE,
    ),
    UserData(
        "tenancy.scim_group_members",
        (),  # ids only
        "The groups of the company's directory that the user is in (SCIM)",
        _OF_DIRECTORY,
        ("group_id",),
        OnDeletion.DELETE,
    ),
    UserData(
        "tenancy.scim_users",
        ("user_name", "address", "former_address", "email", "external_id", "given_name", "family_name")
        + ("display_name", "external_digest", "account_id", "refused"),
        "What the company's directory sent about the user (SCIM)",
        # By the address too, for somebody whose account the row does not name yet.
        "account_id = :user OR (account_id IS NULL AND :email IN (address, former_address, lower(user_name)))",
        ("created_at", "updated_at", "user_name", "email", "external_id", "given_name", "family_name")
        + ("display_name", "active"),
        OnDeletion.DELETE,
    ),
    UserData(
        "identity.user_preferences",
        ("user_id", "locale"),
        "The language the user chose",
        "user_id = :user",
        ("updated_at", "locale"),
        OnDeletion.DELETE,
    ),
    UserData(
        "notifications.preferences",
        ("user_id",),
        "The notices the user chose to get",
        "user_id = :user",
        ("updated_at", "kind", "in_app", "mail"),
        OnDeletion.DELETE,
    ),
    UserData(
        "notifications.deliveries",
        ("status", "error_code"),
        "The mail of the user's notices",
        "notice_id IN (SELECT id FROM notifications.notices WHERE user_id = :user)",
        ("finished_at", "notice_id", "status", "attempts"),
        OnDeletion.CASCADE,
    ),
    UserData(
        "notifications.notices",
        ("user_id",),
        "What the user was told",
        "user_id = :user",
        ("created_at", "id", "kind", "run_id", "plan_version_id", "comment_id", "scope", "in_app", "read_at")
        + ("sop_cycle_id", "sop_stage", "sop_task_id"),
        OnDeletion.DELETE,
    ),
    UserData(
        "forecasting.run_schedules",
        ("saved_by",),
        "Schedules the user saved last, whose end they are told",
        "saved_by = :user",
        ("updated_at", "scope"),
        OnDeletion.CLEAR,
        clears="saved_by",
    ),
    _author("forecasting.runs", "requested_by", "Forecast runs the user asked for"),
    _author("planning.plan_versions", "created_by", "Plan versions the user created"),
    _author("planning.plan_versions", "submitted_by", "Plan versions the user submitted", at="submitted_at"),
    _author("planning.plan_versions", "published_by", "Plan versions the user published", at="published_at"),
    _author("planning.plan_versions", "frozen_by", "Plan versions the user froze", at="frozen_at"),
    _author("planning.adjustments", "created_by", "Plan edits the user made"),
    _author("planning.comments", "created_by", "Comments on plans the user wrote", more=("plan_version_id",)),
    UserData(
        "planning.comment_mentions",
        ("user_id",),
        "Comments on plans that mention the user",
        "user_id = :user",
        ("created_at", "comment_id"),
        OnDeletion.DELETE,
    ),
    _author("inventory.replenishment_calculations", "created_by", "Purchase calculations the user asked for"),
    _author("inventory.policy_simulations", "created_by", "Policy simulations the user asked for"),
    _author("inventory.recommendations", "decided_by", "Purchase suggestions the user decided on", at="decided_at"),
    _author("inventory.purchase_releases", "created_by", "Purchase releases the user made"),
    _author("inventory.supply_networks", "created_by", "Supply networks the user saved", names="version"),
    _author("planning.demand_reviews", "set_by", "Demand reviews the user set", at="set_at", names="plan_version_id"),
    _author("planning.demand_review_owners", "user_id", "Demand reviews the user owns", names="plan_version_id"),
    _author(
        "planning.demand_review_sign_offs",
        "user_id",
        "Plans the user signed off",
        at="signed_at",
        names="plan_version_id",
    ),
    _author("sop.cycles", "created_by", "S&OP cycles the user made"),
    _author(
        "sop.stages", "passed_by", "S&OP stages the user passed", at="passed_at", names="cycle_id", more=("stage",)
    ),
    _author("sop.stage_owners", "user_id", "S&OP stages the user owns", names="cycle_id", more=("stage",)),
    _author("sop.stage_moves", "made_by", "S&OP stages the user passed or reopened", at="made_at", more=("kind",)),
    _author("sop.tasks", "assignee", "S&OP tasks assigned to the user"),
    _author("sop.tasks", "created_by", "S&OP tasks the user made"),
    _author("sop.tasks", "ended_by", "S&OP tasks the user marked done or cancelled", at="ended_at"),
    _author(
        "planning.fva_results",
        "adjuster",
        "What the user's plan edits did to the accuracy",
        at="measured_at",
        names="plan_version_id",
    ),
    _author("identity.api_keys", "created_by", "API keys the user created"),
    _author("webhooks.endpoints", "created_by", "Webhook endpoints the user created"),
    _author("tenancy.member_changes", "requested_by", "Membership changes the user asked for"),
    _author("tenancy.support_accesses", "answered_by", "Support accesses the user answered", at="answered_at"),
    _author("tenancy.support_accesses", "ended_by_user", "Support accesses the user ended", at="ended_at"),
    UserData(
        "suppliers.people",
        ("email", "locale", "error_code"),
        "What a supplier's person may read, for each customer that let them in",
        "person_id = :user",
        ("invited_at", "email", "locale", "accepted_at", "renewed_at", "ends_at", "ended_at"),
        OnDeletion.CLEAR,
        clears="email",
        also="ended_at = COALESCE(ended_at, now())",
    ),
    _author("suppliers.people", "person_id", "Customers that let a supplier's person in", at="invited_at"),
    UserData(
        "suppliers.directory",
        ("person_id",),
        "Which customers let a supplier's person in",
        "person_id = :user",
        (),
        OnDeletion.CASCADE,  # the database takes it out when the access ends
    ),
    UserData(
        "suppliers.copy_openings",
        (),
        "Forecasts that a supplier's person opened",
        "person IN (SELECT id FROM suppliers.people WHERE person_id = :user)",
        ("opened_at", "copy_id"),
        OnDeletion.KEEP,
        reason=_BUSINESS_RECORD,
        kept_for=_RECORD_LIFE,
    ),
    _author("suppliers.suppliers", "created_by", "Suppliers the user created"),
    _author("suppliers.suppliers", "ended_by", "Suppliers the user ended", at="ended_at"),
    _author("suppliers.people", "invited_by", "People of suppliers the user invited", at="invited_at"),
    _author("suppliers.people", "ended_by", "Accesses of suppliers' people the user ended", at="ended_at"),
    _author("suppliers.shares", "created_by", "Shares with suppliers the user created"),
    _author("suppliers.shares", "changed_by", "Shares with suppliers the user changed last", at="changed_at"),
    _author("suppliers.shares", "ended_by", "Shares with suppliers the user ended", at="ended_at"),
    _author("suppliers.copies", "requested_by", "Forecasts for suppliers the user prepared", at="requested_at"),
    _author("suppliers.copies", "sent_by", "Forecasts for suppliers the user sent", at="sent_at"),
    _author("suppliers.copies", "closed_by", "Forecasts for suppliers the user replaced or withdrew", at="closed_at"),
    UserData(
        "audit.events",
        ("actor_id", "target_id", "details", "ip", "user_agent"),
        "What the user did, and what was done to their account",
        "actor_id = :user OR target_id = ANY(CAST(:ids AS text[]))",
        ("occurred_at", "actor_type", "actor_id", "action", "target_type", "target_id", "details", "ip", "user_agent"),
        OnDeletion.KEEP,
        reason="Append-only and sealed: removing an event would look like tampering. It holds ids, never a name",
        kept_for="5 years; address and browser, 6 months",
    ),
    UserData(
        "core.outbox",
        ("payload",),
        "The id of who asked for a run or a purchase calculation, or saved a schedule, until its notice is made",
        "payload ->> 'requested_by' = :user",
        (),
        OnDeletion.KEEP,
        reason="Technical: an event on its way to a worker, with ids only",
        kept_for="Until it is delivered and purged",
    ),
    UserData(
        "platform.idempotency_keys",
        ("response_headers", "response_body"),
        "The stored answer of a request, for one that is repeated",
        "false",  # nothing in it says whose it is
        (),
        OnDeletion.KEEP,
        reason="Technical: it can hold an invited address, and nothing in it says whose it is",
        kept_for="24 hours, then purged daily",
    ),
)


# Columns that hold no user's personal data: by table, every column of a type that could.
OTHER_COLUMNS: Mapping[str, tuple[str, ...]] = {
    # The proof is a hash with a random salt, which goes with the address (08 §10).
    "audit.events": (
        *("actor_type", "action", "target_type", "request_id", "trace_id"),
        *("address_salt", "address_proof"),
    ),
    "billing.invoice_lines": ("kind", "plan"),
    "billing.invoices": ("status", "review_reason", "plan", "currency"),
    "billing.plan_changes": ("plan",),
    "billing.subscriptions": ("plan",),
    "billing.terms": ("negotiated_plan",),
    "billing.usage_daily": ("meter",),
    "billing.usage_warnings": ("meter",),
    "catalog.channels": ("channel_code", "name", "attributes"),
    "catalog.channels_history": ("channel_code", "name", "attributes"),
    "catalog.customers": ("customer_code", "name", "segment", "region", "attributes"),
    "catalog.customers_history": ("customer_code", "name", "segment", "region", "attributes"),
    "catalog.hierarchies": ("dimension",),
    "catalog.hierarchy_leaves": ("member_code",),
    "catalog.hierarchy_levels": ("name",),
    "catalog.hierarchy_nodes": ("node_code", "name"),
    "catalog.hierarchy_versions": ("content_sha256",),
    "catalog.item_locations": ("item_code", "location_code", "source_location_code"),
    "catalog.items": ("item_code", "description", "uom", "lifecycle_status", "attributes"),
    "catalog.items_history": ("item_code", "description", "uom", "lifecycle_status", "attributes"),
    "catalog.locations": (
        "location_code",
        "name",
        "location_type",
        "region",
        "attributes",
        "state",
        "municipality_code",
    ),
    "catalog.locations_history": (
        "location_code",
        "name",
        "location_type",
        "region",
        "attributes",
        "state",
        "municipality_code",
    ),
    "core.consumed_events": ("consumer",),
    "core.due_work": ("kind", "item_id"),
    "core.outbox": ("topic", "failure"),
    "forecasting.events": ("kind", "name", "location_codes"),
    "forecasting.exports": ("kind", "format", "status", "sha256", "error_code"),
    "forecasting.published_runs": ("scope",),
    "forecasting.run_schedules": ("scope", "every", "time_zone"),
    "forecasting.runs": (
        "scope",
        "configuration",
        "configuration_sha256",
        "code_version",
        "status",
        "output_manifest_sha256",
        "error_code",
    ),
    "identity.api_keys": ("name", "secret_sha256", "permissions"),
    "ingestion.agent_plans": ("document", "signature", "public_key"),
    "ingestion.agents": (
        "name",
        "certificate_sha256",
        "status",
        "version",
        "next_certificate_sha256",
        "enrolment_code_sha256",
    ),
    "ingestion.batches": ("dataset", "mapping", "status", "raw_prefix", "problems"),
    "ingestion.column_mappings": ("dataset", "header_signature", "mapping"),
    "ingestion.demand_snapshot_files": ("object_key", "sha256"),
    "ingestion.demand_snapshots": ("grain",),
    "ingestion.dq_batch_profiles": ("dataset", "grain", "period_totals"),
    "ingestion.dq_reports": ("grain", "findings", "totals"),
    "ingestion.dq_series": ("keys",),
    "ingestion.dq_settings": ("referential_integrity",),
    "ingestion.inventory_snapshot_files": ("object_key", "sha256"),
    "ingestion.inventory_snapshots": ("grain",),
    "ingestion.source_mapping_runs": ("code", "database_code"),
    "ingestion.source_mapping_versions": ("mapping", "sha256"),
    "ingestion.source_mappings": ("name", "dataset", "feeds", "status"),
    "ingestion.uploads": (
        "filename",
        "file_format",
        "object_key",
        "status",
        "sha256",
        "header",
        "header_signature",
        "rejection",
        "multipart_id",
    ),
    "inventory.policies": ("item_code", "location_code"),
    "inventory.policy_simulations": ("scope", "changes", "status", "error_code", "method", "skipped", "groups"),
    "inventory.purchase_releases": ("kind",),
    "inventory.recommendations": (
        "kind",
        "state",
        "item_code",
        "location_code",
        "source_location_code",
        "limited_by",
        "reason",
    ),
    "inventory.replenishment_calculations": ("status", "error_code", "skipped"),
    "inventory.segmentation_settings": ("service_levels",),
    "inventory.supply_network_locations": ("location_code", "source_location_code"),
    "notifications.notices": ("kind", "scope", "sop_stage"),
    "notifications.preferences": ("kind",),
    "planning.adjustments": (
        *("operation", "scope", "demand_type", "reason", "status", "error_code"),
        *("rule", "basis"),
    ),
    # The text is the customer's record, as the reason of an edit is. Its author or a tenant admin deletes it.
    "planning.comments": ("scope", "scope_key", "demand_type", "body"),
    "planning.expired_plans": ("scope",),
    "planning.grid_load_failures": ("code",),
    "planning.fva_results": ("demand_type", "hierarchy"),
    "planning.grid_loads": ("kind", "bucket", "demand_types"),
    "planning.plan_version_hierarchies": ("hierarchy",),
    "planning.plan_versions": ("scope", "name", "status"),
    "platform.grant_runs": ("grant_digest", "first_run_id"),
    "platform.idempotency_keys": ("key", "request_hash"),
    "public.alembic_version": ("version_num",),
    "sop.cycles": ("scope", "status", "stage"),
    # Titles and reasons are the customer's record, as the reason of an edit is.
    "sop.stage_moves": ("stage", "kind", "reason"),
    "sop.stage_owners": ("stage",),
    "sop.stages": ("stage",),
    "sop.tasks": ("stage", "title", "status"),
    "suppliers.copies": ("name", "status", "error_code", "missing", "missing_locations"),
    "suppliers.copy_lines": (
        *("item_code", "own_code", "description", "unit"),
        *("location_code", "location_name"),
    ),
    "suppliers.share_items": ("item_code", "own_code"),
    "suppliers.shares": ("name", "scope", "locations"),
    "suppliers.suppliers": ("code", "name"),
    "tenancy.closings": ("reference",),
    "tenancy.erasures": ("held", "reached", "certificate_sha256"),
    "tenancy.feature_flags": ("key",),
    "tenancy.member_changes": ("kind", "status", "error_code"),
    "tenancy.platform_flags": ("key",),
    "tenancy.retention_holds": ("reference",),
    "tenancy.scim_groups": ("display_name", "external_id"),
    "tenancy.sso_connections": (
        "provider",
        "settings",
        "pairs",
        "earlier_pairs",
        "secret",
        "secret_key",
        "status",
        "error_code",
        "reminded",
    ),
    "tenancy.sso_domains": ("name", "token", "state", "error_code"),
    # `requested_by` and `ended_by_platform` are of the Horizon team, in a realm of their own: no user of a tenant.
    "tenancy.support_accesses": ("requested_by", "reason", "answer", "ended_by_platform"),
    "tenancy.support_logins": ("purpose", "login", "password"),
    "tenancy.support_seeds": ("seed",),
    # `requested_by` is a person of the Horizon team, in a realm of their own: no user of a tenant.
    "tenancy.tenant_requests": ("slug", "name", "requested_by", "state", "reason"),
    "tenancy.tenants": ("slug", "name", "status"),
    "webhooks.deliveries": ("event_type", "data", "status", "error_code"),
    "webhooks.endpoints": ("url", "events", "secret", "secret_key", "previous_secret", "previous_secret_key"),
}


_SERIES = ("item_code", "location_code", "customer_code", "channel_code", "demand_type")
# Every column of ClickHouse that can hold text. None holds a user's personal data: a person who asks for something is
# named in PostgreSQL only.
CLICKHOUSE_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "demand_history": ("source", *_SERIES, "observation_state"),
    "forecast": ("source", *_SERIES, "model"),
    "forecast_errors": ("source", *_SERIES),
    "forecast_errors_all": ("source", *_SERIES),
    "forecast_errors_by_code": ("source", *_SERIES),
    "forecast_series": ("source", *_SERIES),
    "forecast_series_by_code": ("source", *_SERIES),
    "hierarchy_members": ("member_code", "nodes"),
    "history_series_by_code": _SERIES,
    "inventory_balance_snapshots": ("bucket",),
    "inventory_balances": ("source", "item_code", "location_code"),
    "inventory_policies": (
        *("source", "item_code", "location_code", "demand_type", "segment", "demand_class", "method", "uncomputed"),
        *("service_level_basis", "lead_time_basis", "lead_time_deviation_basis", "review_basis"),
        *("period_correlation_basis", "series_correlation_basis"),
    ),
    "plan_edits": _SERIES,
    "plan_edits_all": _SERIES,
    "plan_edits_by_code": _SERIES,
    "plan_folds": _SERIES,
    "plan_folds_all": _SERIES,
    "plan_folds_by_code": _SERIES,
    "schema_migrations": ("name", "sha256"),
    "snapshot_files": ("source",),
    "support_keys": ("what", "key_hash"),
}


# What else stays after a deletion: (what, how long, why).
KEPT_ELSEWHERE: tuple[tuple[str, str, str], ...] = (
    (
        "A notice of a run that ended after the deletion: the user's id",
        "90 days",
        "The run was already going. The same command, run again, deletes it",
    ),
    (
        "Digests of the audit log: ids and hashes",
        "6 years",
        "Locked in the audit bucket for 5 of them: nobody can shorten it",
    ),
    ("Workflow histories: the user's id", "The environment's workflow retention", "Technical, with ids only"),
    ("Keycloak's sign-in and admin events: id, e-mail, IP", "30 days", "Security investigation"),
    ("Backups", "Up to 35 days", "Not edited. After a restore the deletions since then run again (runbook)"),
)
