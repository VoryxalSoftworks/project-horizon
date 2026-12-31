"""How long each store keeps what it holds, and what deletes it (issue #464, 02-data-platform §6).

Every table of PostgreSQL and ClickHouse and every prefix of the buckets is here, with its data class. A test compares
the declaration with the databases' catalogs, the lake's layout and the bucket policies, so a new table or prefix fails
until someone decides how long it stays. The same test checks that what is named does enforce it, and that 02 §6 says
the same.

`ERASURE` is what is left when nothing else deletes a row: it stays until its tenant is erased (ADR-0028). It is a
statement of what happens, not a period someone chose. `KEPT_AFTER_ERASURE` is what an erasure leaves, and why.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class RecordClass(StrEnum):
    EVIDENCE = "evidence"  # proves what happened: kept whole, for a time the law or a contract asks for
    PERSONAL = "personal"  # about a user of the platform (horizon.core.personal_data has the columns)
    BUSINESS = "business"  # the customer's data and decisions
    CONFIGURATION = "configuration"  # how the tenant set the product up: the current state only
    DERIVED = "derived"  # can be made again from business data
    TECHNICAL = "technical"  # what the platform needs to run


class EnforcedBy(StrEnum):
    FUNCTION = "database function"  # SECURITY DEFINER: the one way to delete it, for one runtime role
    WORKFLOW = "scheduled workflow"  # a kind of core.due_work
    TRIGGER = "database trigger"  # when another row changes
    TTL = "the table's TTL, by the column"
    CASCADE = "foreign key"  # goes with the row it belongs to
    VIEW = "no rows of its own: reads"  # other tables
    LIFECYCLE = "bucket lifecycle"  # a rule of infra/lake/retention.json
    ERASURE = "erasure of the tenant (#462)"
    PROCESS = "process"  # the one that writes the rows deletes them, as far as a policy lets it
    NOBODY = "nothing: no tenant's data"


@dataclass(frozen=True, slots=True)
class Retention:
    record_class: RecordClass
    kept: str  # how long, in words
    by: EnforcedBy
    name: str = ""  # the function, the workflow's kind, the parent table or the rule


_UNTIL_ERASED = "Until the tenant is erased"


def _until_erased(record_class: RecordClass, kept: str = _UNTIL_ERASED) -> Retention:
    return Retention(record_class, kept, EnforcedBy.ERASURE)


_CONFIGURATION = _until_erased(RecordClass.CONFIGURATION, "While it is set, or until the tenant is erased")
_BUSINESS = _until_erased(RecordClass.BUSINESS)
_MEMBER = _until_erased(RecordClass.PERSONAL, "Until the user is deleted or the tenant is erased")
_NO_TENANT = Retention(RecordClass.TECHNICAL, "Always", EnforcedBy.NOBODY)
_USAGE = Retention(RecordClass.EVIDENCE, "5 years after its month", EnforcedBy.FUNCTION, "billing.expire_usage")
_INVOICE = Retention(
    RecordClass.EVIDENCE, "5 years after the month it was due in", EnforcedBy.FUNCTION, "billing.expire_usage"
)
_RUN = Retention(RecordClass.DERIVED, "With its run: 400 days", EnforcedBy.FUNCTION, "forecasting.expire_runs")
_PLAN = Retention(
    RecordClass.BUSINESS, "Frozen: 2 or 5 years, or the contract's", EnforcedBy.FUNCTION, "planning.expire_frozen_plans"
)
_DEMAND = Retention(
    RecordClass.BUSINESS,
    "The last 26 versions, and those in use",
    EnforcedBy.FUNCTION,
    "ingestion.remove_demand_snapshots",
)
_STOCK = Retention(_DEMAND.record_class, _DEMAND.kept, EnforcedBy.FUNCTION, "ingestion.remove_inventory_snapshots")
_ERASED = Retention(
    RecordClass.EVIDENCE,
    "5 years after the certificate of the tenant's erasure",
    EnforcedBy.FUNCTION,
    "tenancy.expire_erased",
)
_EVENTS = Retention(RecordClass.TECHNICAL, "7 days after delivery", EnforcedBy.WORKFLOW, "outbox-dispatch")

POSTGRESQL: Mapping[str, Retention] = {
    "audit.dropped_months": _NO_TENANT,
    "audit.events": Retention(
        RecordClass.EVIDENCE,
        "5 years after its month; address and browser, 6 months after the event",
        EnforcedBy.FUNCTION,
        "audit.drop_expired_month",
    ),
    "audit.month_holds": _NO_TENANT,
    "billing.invoice_lines": Retention(
        RecordClass.EVIDENCE, "With its invoice", EnforcedBy.CASCADE, "billing.invoices"
    ),
    "billing.invoices": _INVOICE,
    "billing.plan_changes": _until_erased(RecordClass.EVIDENCE),
    "billing.subscriptions": _CONFIGURATION,
    "billing.terms": _CONFIGURATION,
    "billing.usage_daily": _USAGE,
    "billing.usage_warnings": _USAGE,
    "catalog.channels": _BUSINESS,
    "catalog.channels_history": _BUSINESS,
    "catalog.customers": _BUSINESS,
    "catalog.customers_history": _BUSINESS,
    "catalog.hierarchies": _BUSINESS,
    "catalog.hierarchy_leaves": _BUSINESS,
    "catalog.hierarchy_levels": _BUSINESS,
    "catalog.hierarchy_nodes": _BUSINESS,
    "catalog.hierarchy_versions": _BUSINESS,
    "catalog.item_locations": _BUSINESS,
    "catalog.items": _BUSINESS,
    "catalog.items_history": _BUSINESS,
    "catalog.locations": _BUSINESS,
    "catalog.locations_history": _BUSINESS,
    "core.consumed_events": _EVENTS,
    "core.due_work": Retention(
        RecordClass.TECHNICAL, "While the work is due again", EnforcedBy.CASCADE, "tenancy.tenants"
    ),
    "core.outbox": _EVENTS,
    "forecasting.events": _BUSINESS,
    "forecasting.expired_runs": _until_erased(RecordClass.EVIDENCE),
    "forecasting.exports": Retention(  # a plan's: planning.expire_frozen_plans; a release's stays, as it does
        RecordClass.DERIVED, "With its run or its plan", EnforcedBy.FUNCTION, _RUN.name
    ),
    "forecasting.pruned_projections": _RUN,
    "forecasting.published_runs": _CONFIGURATION,
    "forecasting.run_accuracy": _RUN,
    "forecasting.run_pins": _PLAN,
    "forecasting.run_projections": _RUN,
    "forecasting.run_schedules": _CONFIGURATION,
    "forecasting.run_starts": _until_erased(RecordClass.TECHNICAL),  # the next start deletes those of two days ago
    "forecasting.runs": _RUN,
    "identity.api_keys": _until_erased(RecordClass.EVIDENCE),
    "identity.user_preferences": _MEMBER,
    "ingestion.agent_plans": _CONFIGURATION,
    "ingestion.agents": _until_erased(RecordClass.EVIDENCE),
    "ingestion.batches": _BUSINESS,
    "ingestion.column_mappings": _CONFIGURATION,
    "ingestion.demand_snapshot_files": _DEMAND,
    "ingestion.demand_snapshots": _DEMAND,
    "ingestion.dq_batch_profiles": _until_erased(RecordClass.DERIVED),
    "ingestion.dq_readiness": _DEMAND,
    "ingestion.dq_reports": _until_erased(RecordClass.DERIVED),
    "ingestion.dq_series": _until_erased(RecordClass.DERIVED),
    "ingestion.dq_settings": _CONFIGURATION,
    "ingestion.inventory_snapshot_files": _STOCK,
    "ingestion.inventory_snapshots": _STOCK,
    "ingestion.retention_sweeps": _until_erased(RecordClass.TECHNICAL),
    "ingestion.source_mapping_runs": _until_erased(RecordClass.TECHNICAL),
    "ingestion.source_mapping_versions": _CONFIGURATION,
    "ingestion.source_mappings": _CONFIGURATION,
    "ingestion.uploads": _BUSINESS,
    "inventory.policies": _CONFIGURATION,
    "inventory.policy_simulations": _BUSINESS,
    "inventory.purchase_releases": _BUSINESS,
    "inventory.recommendations": _BUSINESS,  # a proposal nobody decided on goes with the second calculation after it
    "inventory.replenishment_calculations": _BUSINESS,
    "inventory.replenishment_automation": _CONFIGURATION,
    "inventory.segmentation_settings": _CONFIGURATION,
    "inventory.supply_network_locations": _CONFIGURATION,
    "inventory.supply_networks": _CONFIGURATION,
    "notifications.deliveries": Retention(
        RecordClass.PERSONAL, "With its notice", EnforcedBy.CASCADE, "notifications.notices"
    ),
    "notifications.notices": Retention(RecordClass.PERSONAL, "90 days", EnforcedBy.WORKFLOW, "notification-mail"),
    "notifications.preferences": _MEMBER,
    "planning.adjustment_folds": _PLAN,
    "planning.adjustments": _PLAN,
    "planning.comment_mentions": Retention(
        RecordClass.PERSONAL, "With its comment", EnforcedBy.CASCADE, "planning.comments"
    ),
    "planning.comments": Retention(
        RecordClass.BUSINESS, "With its plan version", EnforcedBy.CASCADE, "planning.plan_versions"
    ),
    "planning.demand_review_owners": Retention(
        RecordClass.BUSINESS, "With its demand review", EnforcedBy.CASCADE, "planning.demand_reviews"
    ),
    "planning.demand_review_sign_offs": Retention(
        RecordClass.BUSINESS, "With its owner's row", EnforcedBy.CASCADE, "planning.demand_review_owners"
    ),
    "planning.demand_reviews": Retention(
        RecordClass.BUSINESS, "With its plan version", EnforcedBy.CASCADE, "planning.plan_versions"
    ),
    "planning.expired_plans": _until_erased(RecordClass.EVIDENCE),
    "planning.fva_results": Retention(
        RecordClass.DERIVED, "With its plan's comparison", EnforcedBy.CASCADE, "planning.plan_accuracy"
    ),
    "planning.grid_load_failures": _PLAN,
    "planning.grid_loads": Retention(
        RecordClass.TECHNICAL,
        "A run's: with it. A hierarchy's: until the tenant is erased",
        EnforcedBy.FUNCTION,
        _RUN.name,
    ),
    "planning.plan_accuracy": Retention(
        RecordClass.DERIVED, "With its plan version", EnforcedBy.CASCADE, "planning.plan_versions"
    ),
    "planning.plan_version_hierarchies": _PLAN,
    "planning.plan_versions": _PLAN,
    "platform.grant_runs": Retention(
        RecordClass.TECHNICAL, "Until the grant expires", EnforcedBy.WORKFLOW, "grant-runs-purge"
    ),
    "platform.idempotency_keys": Retention(RecordClass.TECHNICAL, "24 hours", EnforcedBy.WORKFLOW, "idempotency-purge"),
    "public.alembic_version": _NO_TENANT,
    "sop.cycles": _BUSINESS,
    "sop.stage_moves": Retention(RecordClass.BUSINESS, "With its cycle", EnforcedBy.CASCADE, "sop.stages"),
    "sop.stage_owners": Retention(RecordClass.BUSINESS, "With its cycle", EnforcedBy.CASCADE, "sop.stages"),
    "sop.stages": Retention(RecordClass.BUSINESS, "With its cycle", EnforcedBy.CASCADE, "sop.cycles"),
    "sop.tasks": Retention(RecordClass.BUSINESS, "With its cycle", EnforcedBy.CASCADE, "sop.stages"),
    "suppliers.copies": _until_erased(RecordClass.EVIDENCE),  # who sent what to whom, and when
    "suppliers.copy_lines": Retention(
        RecordClass.BUSINESS, "90 days after the copy was replaced or withdrawn", EnforcedBy.WORKFLOW, "supplier-copies"
    ),
    "suppliers.copy_openings": _until_erased(RecordClass.EVIDENCE),
    "suppliers.directory": _until_erased(
        RecordClass.PERSONAL, "While the person has access, or until the tenant is erased"
    ),
    "suppliers.people": _until_erased(RecordClass.PERSONAL),  # the address goes with the access
    "suppliers.share_items": _BUSINESS,
    "suppliers.shares": _BUSINESS,
    "suppliers.suppliers": _BUSINESS,
    "tenancy.clickhouse_users": _until_erased(RecordClass.TECHNICAL),
    "tenancy.closings": _ERASED,
    "tenancy.erasures": _ERASED,
    "tenancy.feature_flags": _CONFIGURATION,
    "tenancy.member_changes": _until_erased(RecordClass.PERSONAL),
    "tenancy.members": _MEMBER,
    "tenancy.platform_flags": _CONFIGURATION,
    "tenancy.retention_holds": _CONFIGURATION,
    "tenancy.scim_group_changes": Retention(
        RecordClass.TECHNICAL, "Until the change is made", EnforcedBy.PROCESS, "horizon.entrypoints.worker"
    ),
    "tenancy.scim_group_members": _until_erased(
        RecordClass.PERSONAL, "While the user is in the group, or until the tenant is erased"
    ),
    "tenancy.scim_groups": _CONFIGURATION,
    "tenancy.scim_users": _until_erased(RecordClass.PERSONAL),
    "tenancy.support_accesses": _until_erased(RecordClass.EVIDENCE),
    "tenancy.support_logins": _NO_TENANT,
    "tenancy.support_seeds": Retention(
        RecordClass.TECHNICAL,
        "Until the access ends, 4 hours at most",
        EnforcedBy.TRIGGER,
        "tenancy.support_access_seed",
    ),
    "tenancy.sso_connections": _CONFIGURATION,
    "tenancy.sso_domains": _CONFIGURATION,
    "tenancy.tenant_requests": Retention(
        RecordClass.EVIDENCE, "90 days after it ended", EnforcedBy.PROCESS, "horizon.entrypoints.provisioner"
    ),
    "tenancy.tenants": Retention(_CONFIGURATION.record_class, _ERASED.kept, _ERASED.by, _ERASED.name),
    "webhooks.deliveries": Retention(RecordClass.TECHNICAL, "90 days", EnforcedBy.WORKFLOW, "webhook-delivery"),
    "webhooks.endpoints": _CONFIGURATION,
}

BACKUP_DAYS = 35  # the longest life of a copy of any store (12-observability-and-reliability §4, #119)


@dataclass(frozen=True, slots=True)
class Kept:
    """A table that stays after its tenant's erasure."""

    why: str
    how_long: str
    basis: str  # the law's text; what is a reading of it is in 08-multi-tenancy-and-security §8


_PAPERS = "Código Civil, art. 1.194 and art. 206, §5, I"
_AFTER = "5 years after the certificate"

# The tables that the erasure of a tenant leaves, each with its reason. Every other one with a `tenant_id` is erased,
# with nothing to declare: the database takes them from its catalog (`tenancy.kept_after_erasure`, which a test compares
# with this).
KEPT_AFTER_ERASURE: Mapping[str, Kept] = {
    "audit.events": Kept(
        "The record of what was done with the data: ids, never a name. Append-only and sealed",
        "5 years after the month of each event; its address and browser, 6 months after the event",
        "LGPD, art. 37 with art. 16, I; Marco Civil, art. 15 for the address and the browser",
    ),
    "billing.invoice_lines": Kept("What an invoice is made of", "With its invoice", _PAPERS),
    "billing.invoices": Kept("What was charged, and when it was due", _INVOICE.kept, _PAPERS),
    "billing.usage_daily": Kept("Supports what was charged", "5 years after its month", _PAPERS),
    "billing.usage_warnings": Kept("Supports what was charged", "5 years after its month", _PAPERS),
    "core.due_work": Kept(
        "When the scheduler looks again at what is kept: a date and the tenant's id",
        "Until nothing else is left",
        "LGPD, art. 16: it is what ends the retention",
    ),
    "tenancy.closings": Kept("Proves the request, and when it was made", _AFTER, _PAPERS),
    "tenancy.erasures": Kept("Proves the erasure", _AFTER, f"{_PAPERS}; LGPD, art. 6, X and art. 37"),
    "tenancy.retention_holds": Kept(
        "A hold made after the erasure keeps the records above", "Until it is released", "The order or the lawsuit"
    ),
}

_PROJECTION = Retention(
    RecordClass.DERIVED, "7 days after nothing uses it", EnforcedBy.WORKFLOW, "projection-retention"
)
_GRID_RUN = Retention(RecordClass.DERIVED, _RUN.kept, EnforcedBy.WORKFLOW, "run-retention")
_GRID_PLAN = Retention(RecordClass.BUSINESS, _PLAN.kept, EnforcedBy.WORKFLOW, "plan-retention")


def _reads(table: str) -> Retention:
    return Retention(RecordClass.DERIVED, f"As `{table}` and its table by code", EnforcedBy.VIEW, table)


CLICKHOUSE: Mapping[str, Retention] = {
    "demand_history": _PROJECTION,
    "forecast": _PROJECTION,
    "forecast_errors": _PROJECTION,
    "forecast_errors_all": _reads("forecast_errors"),
    "forecast_errors_by_code": _PROJECTION,
    "forecast_series": _GRID_RUN,
    "forecast_series_by_code": _GRID_RUN,
    "hierarchy_members": _until_erased(RecordClass.DERIVED),
    "history_series_by_code": _GRID_RUN,
    "inventory_balance_snapshots": _PROJECTION,
    "inventory_balances": _PROJECTION,
    "inventory_policies": _PROJECTION,
    "plan_edits": _GRID_PLAN,
    "plan_edits_all": _reads("plan_edits"),
    "plan_edits_by_code": _GRID_PLAN,
    "plan_folds": _GRID_PLAN,
    "plan_folds_all": _reads("plan_folds"),
    "plan_folds_by_code": _GRID_PLAN,
    "schema_migrations": _NO_TENANT,
    "snapshot_files": _PROJECTION,
    "support_keys": Retention(RecordClass.TECHNICAL, "A day after the key's time", EnforcedBy.TTL, "valid_until"),
}

# Prefixes of the lake bucket, under `tenant={id}/` where `tenant=*/` says so, and of the audit bucket.
BUCKETS: Mapping[str, Retention] = {
    "audit/": Retention(RecordClass.EVIDENCE, "6 years", EnforcedBy.LIFECYCLE, "audit_digests"),
    "benchmarks/public/": _NO_TENANT,
    "models/": _NO_TENANT,
    "tenant=*/curated/": _DEMAND,
    "tenant=*/exports/": Retention(RecordClass.DERIVED, "7 days", EnforcedBy.LIFECYCLE, "exports"),
    "tenant=*/features/": _until_erased(RecordClass.DERIVED, "Nothing writes there yet"),
    "tenant=*/outputs/forecast_runs/": _GRID_RUN,
    "tenant=*/raw/": Retention(RecordClass.BUSINESS, "3 years", EnforcedBy.LIFECYCLE, "raw"),
    "tenant=*/uploads/": Retention(RecordClass.BUSINESS, "30 days", EnforcedBy.LIFECYCLE, "uploads"),
}


def documented() -> list[tuple[str, str, str, str]]:
    """The rows of the table in 02-data-platform §6: what is kept alike is one row."""
    found: list[tuple[str, str, str, str]] = []
    for store, declared in (("PostgreSQL", POSTGRESQL), ("ClickHouse", CLICKHOUSE), ("Buckets", BUCKETS)):
        alike: dict[Retention, list[str]] = {}
        for name, retention in declared.items():
            alike.setdefault(retention, []).append(f"`{name}`")
        for retention, names in alike.items():
            by = retention.by.value + (f" `{retention.name}`" if retention.name else "")
            found.append((f"{store}: {', '.join(names)}", retention.record_class.value, retention.kept, by))
    return found
