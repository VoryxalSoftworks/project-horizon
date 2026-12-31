"""tenancy, support: support sees plans, schedules, settings and connections of an access approved for them (issue #595,
ADR-0034).

- What support may see is a list with a version. `tenancy.support_accesses.list_version` is that of the list which the
  tenant admin saw when approving. Every access from before has 1: forecast runs, data loads and their quality reports.
  Only the step that approves sets it, by a trigger of its own.
- `support.reading` answers for a view only when the access was approved for a list that has it, and never for a view
  that it does not know.
- Version 2 adds eight views. Whatever shows more, a view or a column, is a new version of the list in a migration of
  its own.

Revision ID: d7a4c2e81b56
Revises: 9d2c47e8b1f5
Create Date: 2026-12-30 19:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d7a4c2e81b56"
down_revision: str | Sequence[str] | None = "9d2c47e8b1f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"
REFUSED = "USING ERRCODE = 'check_violation'"

FIRST = ("forecast_runs", "data_loads", "data_quality")  # version 1, of 3f7a9c1e5d24

# Runs beside `support_access_steps`, which lets a statement take one step only: naming a version is none by itself.
LIST = f"""
CREATE FUNCTION tenancy.support_access_list() RETURNS trigger LANGUAGE plpgsql {SAFE} AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.list_version := 1;
    ELSIF NEW.list_version IS DISTINCT FROM OLD.list_version
          AND (OLD.answer IS NOT NULL OR NEW.answer IS DISTINCT FROM 'approved') THEN
        RAISE EXCEPTION 'only an approval says which list it is for' {REFUSED};
    END IF;
    RETURN NEW;
END
$$
"""

# As 3f7a9c1e5d24 made it, whose comments say why each condition is there, and with the list where `{since}` and
# `{covered}` stand.
READING = f"""
CREATE OR REPLACE FUNCTION support.reading(what text) RETURNS uuid LANGUAGE plpgsql STABLE SECURITY DEFINER {SAFE} AS $$
DECLARE
    tenant uuid := {TENANT};
    record_id uuid := NULLIF(current_setting('app.support_read', true), '')::uuid;
    clock timestamptz := clock_timestamp();
    earliest timestamptz := clock - interval '30 seconds';
    latest timestamptz := clock + interval '5 seconds';
    reader text;
    access text;
    {{since}}
BEGIN
    IF tenant IS NULL OR record_id IS NULL OR what IS NULL
       OR pg_current_xact_id_if_assigned() IS NOT NULL
       OR current_setting('transaction_isolation') <> 'read committed' THEN
        RETURN NULL;
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: show nothing otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RETURN NULL;
    END IF;
    SELECT e.actor_id, e.target_id INTO reader, access FROM audit.events e
    WHERE e.tenant_id = tenant AND e.occurred_at > earliest AND e.occurred_at < latest AND e.id = record_id
      AND e.action = 'support_access.read' AND e.actor_type = 'platform_admin'
      AND e.target_type = 'support_access' AND e.details ->> 'view' = what;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    RETURN (
        SELECT a.tenant_id FROM tenancy.support_accesses a JOIN tenancy.tenants t ON t.id = a.tenant_id
        WHERE a.tenant_id = tenant AND a.id::text = access AND a.requested_by = reader
          AND a.answer = 'approved' AND a.ended_at IS NULL AND a.ends_at > clock AND t.status = 'active'{{covered}}
    );
END
$$
"""  # noqa: S608 - module constants only


def _typed(column: str) -> str:
    """Text that somebody typed, without what looks like an e-mail address."""
    return f"regexp_replace({column}, '[^[:space:]@]+(@[^[:space:]@]+)+', '…@…', 'g')"


def _fields(document: str, *names: str) -> str:
    """These fields of a JSON object, and no other that it may have; null when it is not there."""
    pairs = ", ".join(f"'{name}', {document} -> '{name}'" for name in names)
    return f"CASE WHEN jsonb_typeof({document}) = 'object' THEN jsonb_build_object({pairs}) END"


# A mapping's document, field by field: one added later is not shown. The values of its filters and its constants are
# whatever the tenant typed (a customer, a tax number, somebody's address): a filter says how many it has, and a
# constant that it is one.
DEFINITION = f"""
    jsonb_build_object(
        'source', v.mapping -> 'source',
        'dataset', v.mapping -> 'dataset',
        'relation', {_fields("(v.mapping -> 'relation')", "schema", "name")},
        'columns', (
            SELECT jsonb_object_agg(c.key, CASE WHEN c.value ->> 'kind' IN ('column', 'sum')
                                                THEN {_fields("c.value", "kind", "value")}
                                                ELSE {_fields("c.value", "kind")} END)
            FROM jsonb_each(v.mapping -> 'columns') c
        ),
        'filters', (
            SELECT coalesce(jsonb_agg(jsonb_build_object(
                'column', f.value -> 'column', 'op', f.value -> 'op',
                'values', jsonb_array_length(f.value -> 'values')) ORDER BY f.place), '[]')
            FROM jsonb_array_elements(v.mapping -> 'filters') WITH ORDINALITY f(value, place)
        ),
        'grain', {_fields("(v.mapping -> 'grain')", "keys", "bucket")},
        'watermark', {_fields("(v.mapping -> 'watermark')", "column", "kind", "overlap")},
        'history_from', v.mapping -> 'history_from',
        'reread', {_fields("(v.mapping -> 'reread')", "periods", "full_every_days")},
        'schedule', {_fields("(v.mapping -> 'schedule')", "every_minutes", "daily_at")},
        'text_dates', v.mapping -> 'text_dates',
        'time_zone', v.mapping -> 'time_zone'
    )
"""  # noqa: S608 - module constants only

# Every column is chosen: no id of a user, no secret, key or hash, no address of a webhook. As in 3f7a9c1e5d24, each
# view has its order inside, that of an index, and looks up what is beside a row for each row shown, in the row's own
# tenant.
VIEWS = {
    # Its deadline is the only thing of its demand review that is not a person.
    "plan_versions": f"""
        SELECT p.id, p.scope, p.version, {_typed("p.name")} AS name, p.status, p.revision, p.run_id, p.based_on,
               p.created_at, p.submitted_at, r.due_at AS review_due_at, p.published_at, p.freezes_at, p.superseded_at,
               p.frozen_at
        FROM planning.plan_versions p
        LEFT JOIN LATERAL (
            SELECT one.due_at FROM planning.demand_reviews one
            WHERE one.tenant_id = p.tenant_id AND one.plan_version_id = p.id LIMIT 1
        ) r ON true
    """,  # noqa: S608 - module constants only
    # `forecast-run` is `SCHEDULE_KIND`. A paused schedule has no row there. `core.due_work` has no row-level security.
    "forecast_schedules": """
        SELECT s.scope, s.every, s.weekday, s.at_time, s.time_zone, s.paused, s.created_at, s.updated_at,
               d.due_at AS next_start_at, d.attempts AS failed_starts
        FROM forecasting.run_schedules s
        LEFT JOIN LATERAL (
            SELECT one.due_at, one.attempts FROM core.due_work one
            WHERE one.tenant_id = s.tenant_id AND one.kind = 'forecast-run' AND one.item_id = s.scope LIMIT 1
        ) d ON true
    """,
    # One row. What the tenant never saved is null: the product's default applies. The inventory defaults are the row of
    # `inventory.policies` without an item.
    "settings": """
        SELECT q.referential_integrity, q.updated_at AS quality_changed_at,
               g.a_share, g.b_share, g.x_limit, g.y_limit, g.service_levels, g.recorded_at AS segmentation_changed_at,
               p.lead_time_days, p.lead_time_deviation_days, p.review_days, p.recorded_at AS inventory_changed_at
        FROM (SELECT id AS tenant_id FROM tenancy.tenants) t
        LEFT JOIN LATERAL (
            SELECT * FROM ingestion.dq_settings one WHERE one.tenant_id = t.tenant_id LIMIT 1
        ) q ON true
        LEFT JOIN LATERAL (
            SELECT * FROM inventory.segmentation_settings one WHERE one.tenant_id = t.tenant_id
            ORDER BY one.recorded_at DESC, one.id DESC LIMIT 1
        ) g ON true
        LEFT JOIN LATERAL (
            SELECT * FROM inventory.policies one
            WHERE one.tenant_id = t.tenant_id AND one.item_code = '' AND one.location_code = ''
            ORDER BY one.recorded_at DESC, one.id DESC LIMIT 1
        ) p ON true
    """,
    "agents": f"""
        SELECT a.id, {_typed("a.name")} AS name, a.status, a.version, a.created_at, a.enrolment_expires_at,
               a.certificate_expires_at, a.last_seen_at, a.revoked_at
        FROM ingestion.agents a
    """,  # noqa: S608 - module constants only
    "source_mappings": f"""
        SELECT m.id, m.agent_id, {_typed("m.name")} AS name, m.dataset, m.feeds, m.status, m.latest_version,
               m.approved_version, m.created_at, r.version AS run_version, r.code AS run_code,
               r.database_code AS run_database_code, r.ran_at, r.read_through
        FROM ingestion.source_mappings m
        LEFT JOIN LATERAL (
            SELECT * FROM ingestion.source_mapping_runs one
            WHERE one.tenant_id = m.tenant_id AND one.mapping_id = m.id LIMIT 1
        ) r ON true
    """,  # noqa: S608 - module constants only
    "source_mapping_versions": f"""
        SELECT v.mapping_id, v.version, v.created_at, v.approved_at, {DEFINITION} AS definition
        FROM ingestion.source_mapping_versions v
    """,  # noqa: S608 - module constants only
    # The host only, as the audit log has it: the path and the query are where a token would be.
    "webhooks": """
        SELECT e.id, lower(substring(e.url FROM '^https://([^/?#:]+)')) AS host, e.events, e.created_at,
               e.failing_since, e.disabled_at
        FROM webhooks.endpoints e
    """,
    "webhook_deliveries": """
        SELECT d.id, d.endpoint_id AS webhook_id, d.event_id, d.event_type, d.event_at, d.status, d.attempts,
               CASE WHEN d.status = 'pending' THEN d.next_attempt_at END AS next_attempt_at, d.response_status,
               d.error_code, d.created_at, d.finished_at
        FROM webhooks.deliveries d
    """,
}
ROWS = {  # the table whose rows each view shows
    "plan_versions": "p",
    "forecast_schedules": "s",
    "settings": "t",
    "agents": "a",
    "source_mappings": "m",
    "source_mapping_versions": "v",
    "webhooks": "e",
    "webhook_deliveries": "d",
}
ORDERS = {
    "plan_versions": "ORDER BY p.created_at DESC, p.id DESC",  # the index ix_plan_versions_newest
    # The others by their primary keys. The ids are in the order of their time.
    "forecast_schedules": "ORDER BY s.scope",
    "agents": "ORDER BY a.id DESC",
    "source_mappings": "ORDER BY m.id DESC",
    "source_mapping_versions": "ORDER BY v.mapping_id DESC, v.version DESC",
    "webhooks": "ORDER BY e.id DESC",
    "webhook_deliveries": "ORDER BY d.id DESC",
}


def _named(views: Sequence[str]) -> str:
    return ", ".join(f"'{view}'" for view in views)


SINCE = f"""list smallint := CASE
        WHEN what IN ({_named(FIRST)}) THEN 1
        WHEN what IN ({_named(tuple(VIEWS))}) THEN 2
    END;  -- the version of the list that has the view first; null, which nothing covers, for one it does not know"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE tenancy.support_accesses ADD COLUMN list_version smallint NOT NULL DEFAULT 1 "
        "CONSTRAINT support_accesses_list CHECK (list_version BETWEEN 1 AND 2)"
    )
    op.execute(LIST)
    op.execute("REVOKE ALL ON FUNCTION tenancy.support_access_list() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER support_access_list BEFORE INSERT OR UPDATE ON tenancy.support_accesses "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.support_access_list()"
    )
    op.execute("GRANT UPDATE (list_version) ON tenancy.support_accesses TO api_rt")
    op.execute("GRANT SELECT (list_version) ON tenancy.support_accesses TO console_rt")
    op.execute(READING.format(since=SINCE, covered=" AND a.list_version >= list"))
    for name, query in VIEWS.items():
        op.execute(
            f"CREATE VIEW support.{name} WITH (security_barrier) AS {query} "
            f"WHERE {ROWS[name]}.tenant_id = (SELECT support.reading('{name}')) {ORDERS.get(name, '')}"
        )
        op.execute(f"GRANT SELECT ON support.{name} TO console_rt")


def downgrade() -> None:
    for name in VIEWS:
        op.execute(f"DROP VIEW support.{name}")
    op.execute(READING.format(since="", covered=""))
    op.execute("DROP TRIGGER support_access_list ON tenancy.support_accesses")
    op.execute("DROP FUNCTION tenancy.support_access_list()")
    op.execute("ALTER TABLE tenancy.support_accesses DROP COLUMN list_version")
