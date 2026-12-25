"""Retention of forecast runs and frozen plans (#463, 02-data-platform §4.4 and §6).

- `forecasting.runs_past_retention()` and `planning.frozen_plans_past_retention()`: the rule. They list, in the caller's
  tenant, the runs that ended more than 400 days ago and the frozen plans past their period, each with what still holds
  it (`held_by`; null: due). Read-only, with the caller's own rights: the operator's preview reads them too.
- `forecasting.expire_runs(max_runs, caller_clock)` and `planning.expire_frozen_plans(max_plans, caller_clock)`: delete
  what the rule says is due, and everything in PostgreSQL that belongs to it. They return how many went and how many
  wait.
  - `SECURITY DEFINER`, owned by the migration owner, and only `worker_rt` may execute them. The runtime roles still
    hold no `DELETE` on these tables, and a caller cannot name a run, a plan or a date.
  - Like `ingestion.remove_demand_snapshots`, they refuse to run without a bound tenant, name it in every statement, and
    refuse an owner that row-level security would not bind.
  - Time is the database's. They refuse when the caller's clock is more than a day away from it: one is wrong.
  - At most 500 runs and 50 plans of a tenant go in a week, however often they are called.
  - What is due is locked, and then the rule is asked again: a plan made meanwhile keeps its run.
- `forecasting.expired_runs` and `planning.expired_plans`: what was deleted, written in the same transaction. The lake
  and ClickHouse are emptied from these rows. A row is closed, once, at least 7 days after it was written. The numbers
  of deleted plans stay used.
- `tenancy.retention_holds`: a tenant in it loses neither runs nor plans. Making a hold waits for a pass that runs.
- `billing.subscriptions.frozen_plan_years`: how long the contract keeps frozen plans, in place of the plan's period; at
  least 2. A trigger writes `updated_at` when the plan or this changes: no frozen plan goes for 30 days after it.
- `planning.plan_versions.based_on` becomes empty when the version it names is deleted, and only then.

A table that starts to reference a run or a plan version must be added to these functions; a test fails until it is.

Revision ID: c5a8e1f4d729
Revises: a4f8d2c6b173
Create Date: 2026-12-26 01:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "c5a8e1f4d729"
down_revision: str | Sequence[str] | None = "a4f8d2c6b173"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SAFE = "SET search_path = pg_catalog, pg_temp SET timezone = 'UTC'"

RUNS_PAST = f"""
CREATE FUNCTION forecasting.runs_past_retention()
RETURNS TABLE (run_id uuid, ended_at timestamptz, held_by text)
LANGUAGE sql STABLE {SAFE}
AS $$
    WITH compared AS MATERIALIZED (  -- a run being computed reads the errors of the one it compares its models with
        SELECT n.configuration #>> '{{stability,previous_run}}' AS run_id FROM forecasting.runs n
        WHERE n.tenant_id = {TENANT} AND n.status = 'running' AND n.created_at > now() - interval '760 minutes'
    )
    , due_plans AS MATERIALIZED (
        SELECT d.plan_version_id FROM planning.frozen_plans_past_retention() d WHERE d.held_by IS NULL
    )
    SELECT r.id, e.ended_at, CASE
        WHEN EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = r.tenant_id) THEN 'hold'
        WHEN EXISTS (
            SELECT 1 FROM forecasting.published_runs p WHERE p.tenant_id = r.tenant_id AND p.run_id = r.id
        ) THEN 'published'
        WHEN EXISTS (
            SELECT 1 FROM forecasting.run_pins p WHERE p.tenant_id = r.tenant_id AND p.run_id = r.id
        ) AND (EXISTS (
            SELECT 1 FROM planning.plan_versions v WHERE v.tenant_id = r.tenant_id AND v.run_id = r.id
              AND v.id NOT IN (SELECT d.plan_version_id FROM due_plans d)
        ) OR NOT EXISTS (
            SELECT 1 FROM planning.plan_versions v WHERE v.tenant_id = r.tenant_id AND v.run_id = r.id
        )) THEN 'plan'
        WHEN EXISTS (
            SELECT 1 FROM forecasting.exports x
            WHERE x.tenant_id = r.tenant_id AND x.run_id = r.id AND x.expires_at > now()
        ) THEN 'export'
        WHEN r.id::text IN (SELECT c.run_id FROM compared c WHERE c.run_id IS NOT NULL) THEN 'running_run'
        WHEN EXISTS (  -- all its plans are due: it goes after them, the same night
            SELECT 1 FROM forecasting.run_pins p WHERE p.tenant_id = r.tenant_id AND p.run_id = r.id
        ) THEN 'due_plans'
    END
    FROM forecasting.runs r
    -- One that never ended lived 12 h 40 min at most (RUN_LIFETIME).
    CROSS JOIN LATERAL (SELECT coalesce(r.finished_at, r.created_at + interval '760 minutes') AS ended_at) e
    WHERE r.tenant_id = {TENANT} AND e.ended_at < now() - interval '9600 hours'  -- 400 days
$$
"""  # noqa: S608

PLANS_PAST = f"""
CREATE FUNCTION planning.frozen_plans_past_retention()
RETURNS TABLE (plan_version_id uuid, scope text, version integer, frozen_at timestamptz, held_by text)
LANGUAGE sql STABLE {SAFE}
AS $$
    SELECT v.id, v.scope, v.version, v.frozen_at, CASE
        WHEN EXISTS (SELECT 1 FROM tenancy.retention_holds h WHERE h.tenant_id = v.tenant_id) THEN 'hold'
        WHEN period.years IS NULL THEN 'no_period'
        WHEN period.updated_at > now() - interval '30 days' THEN 'period_changed'
        WHEN EXISTS (
            SELECT 1 FROM forecasting.exports x
            WHERE x.tenant_id = v.tenant_id AND x.plan_version_id = v.id AND x.expires_at > now()
        ) THEN 'export'
        WHEN EXISTS (  -- the edits it took are still compared with those here
            SELECT 1 FROM planning.plan_versions n
            WHERE n.tenant_id = v.tenant_id AND n.based_on = v.id AND n.status IN ('draft', 'in_review')
        ) THEN 'newer_draft'
    END
    FROM planning.plan_versions v
    LEFT JOIN LATERAL (
        SELECT s.updated_at, coalesce(
            s.frozen_plan_years, CASE s.plan WHEN 'essencial' THEN 2 WHEN 'profissional' THEN 5 END  -- pricing §3
        ) AS years
        FROM billing.subscriptions s WHERE s.tenant_id = v.tenant_id
    ) period ON true
    WHERE v.tenant_id = {TENANT} AND v.status = 'frozen'
      AND v.frozen_at + make_interval(years => greatest(coalesce(period.years, 2), 2)) < now()
$$
"""  # noqa: S608


def guards(limit: str, most: int) -> str:
    return f"""
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'no tenant is bound' USING ERRCODE = '42501';
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: refuse to run otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the owner of this function must be bound by row-level security' USING ERRCODE = '42501';
    END IF;
    IF {limit} IS NULL OR {limit} NOT BETWEEN 1 AND {most} THEN
        RAISE EXCEPTION '{limit} must be between 1 and {most}' USING ERRCODE = '22023';
    END IF;
    IF caller_clock IS NULL OR caller_clock NOT BETWEEN now() - interval '1 day' AND now() + interval '1 day' THEN
        RAISE EXCEPTION 'the clocks of the caller and the database differ: nothing is deleted'
            USING ERRCODE = '22023';
    END IF;
    -- The lock of a plan being made from a run (pins_table.lock_pins builds the same key).
    PERFORM pg_advisory_xact_lock(hashtextextended('forecasting.run_pins:' || current_setting('app.tenant_id'), 0));
"""  # noqa: S608


EXPIRE_RUNS = f"""
CREATE FUNCTION forecasting.expire_runs(max_runs integer, caller_clock timestamptz)
RETURNS TABLE (expired integer, waiting integer)
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    doomed uuid[];
    past integer;
    allowed integer;
BEGIN
    {guards("max_runs", 500)}
    -- The cap is on the week, not on the call: a pass that is retried does not delete another 500.
    SELECT greatest(least(max_runs, 500 - count(*)), 0) INTO allowed
    FROM forecasting.expired_runs e WHERE e.tenant_id = tenant AND e.expired_at > now() - interval '144 hours';
    SELECT array_agg(x.run_id) INTO doomed FROM (
        SELECT d.run_id FROM forecasting.runs_past_retention() d
        WHERE d.held_by IS NULL ORDER BY d.ended_at, d.run_id LIMIT allowed
    ) x;
    -- Whoever publishes or exports one of them holds its row: wait for them, then ask again.
    PERFORM 1 FROM forecasting.runs r WHERE r.tenant_id = tenant AND r.id = ANY (doomed) ORDER BY r.id FOR UPDATE;
    SELECT count(*), array_agg(d.run_id) FILTER (WHERE d.run_id = ANY (doomed)) INTO past, doomed
    FROM forecasting.runs_past_retention() d WHERE d.held_by IS NULL;
    doomed := coalesce(doomed, '{{}}');

    INSERT INTO forecasting.expired_runs (tenant_id, run_id) SELECT tenant, unnest(doomed);
    DELETE FROM forecasting.exports x WHERE x.tenant_id = tenant AND x.run_id = ANY (doomed);
    DELETE FROM forecasting.run_accuracy x WHERE x.tenant_id = tenant AND x.run_id = ANY (doomed);
    DELETE FROM forecasting.run_projections x WHERE x.tenant_id = tenant AND x.run_id = ANY (doomed);
    DELETE FROM forecasting.pruned_projections x WHERE x.tenant_id = tenant AND x.run_id = ANY (doomed);
    DELETE FROM planning.grid_loads x WHERE x.tenant_id = tenant AND x.kind = 'run' AND x.target_id = ANY (doomed);
    DELETE FROM forecasting.runs r WHERE r.tenant_id = tenant AND r.id = ANY (doomed);
    RETURN QUERY SELECT cardinality(doomed), past - cardinality(doomed);
END
$$
"""  # noqa: S608

EXPIRE_PLANS = f"""
CREATE FUNCTION planning.expire_frozen_plans(max_plans integer, caller_clock timestamptz)
RETURNS TABLE (expired integer, waiting integer, pins integer)
LANGUAGE plpgsql SECURITY DEFINER {SAFE}
AS $$
DECLARE
    tenant uuid := {TENANT};
    doomed uuid[];
    runs uuid[];
    past integer;
    unpinned integer;
    allowed integer;
BEGIN
    {guards("max_plans", 50)}
    -- The cap is on the week, not on the call: a pass that is retried does not delete another 50.
    SELECT greatest(least(max_plans, 50 - count(*)), 0) INTO allowed
    FROM planning.expired_plans e WHERE e.tenant_id = tenant AND e.expired_at > now() - interval '144 hours';
    SELECT array_agg(x.plan_version_id) INTO doomed FROM (
        SELECT d.plan_version_id FROM planning.frozen_plans_past_retention() d
        WHERE d.held_by IS NULL ORDER BY d.frozen_at, d.plan_version_id LIMIT allowed
    ) x;
    -- Whoever copies or exports one of them holds its row: wait for them, then ask again.
    PERFORM 1 FROM planning.plan_versions v WHERE v.tenant_id = tenant AND v.id = ANY (doomed) ORDER BY v.id FOR UPDATE;
    SELECT count(*), array_agg(d.plan_version_id) FILTER (WHERE d.plan_version_id = ANY (doomed)) INTO past, doomed
    FROM planning.frozen_plans_past_retention() d WHERE d.held_by IS NULL;
    doomed := coalesce(doomed, '{{}}');
    SELECT array_agg(DISTINCT v.run_id) INTO runs
    FROM planning.plan_versions v WHERE v.tenant_id = tenant AND v.id = ANY (doomed);

    INSERT INTO planning.expired_plans (tenant_id, plan_version_id, scope, version)
    SELECT v.tenant_id, v.id, v.scope, v.version
    FROM planning.plan_versions v WHERE v.tenant_id = tenant AND v.id = ANY (doomed);
    UPDATE planning.plan_versions v SET based_on = NULL
    WHERE v.tenant_id = tenant AND v.based_on = ANY (doomed) AND NOT v.id = ANY (doomed);
    DELETE FROM planning.adjustment_folds x WHERE x.tenant_id = tenant AND x.plan_version_id = ANY (doomed);
    DELETE FROM planning.adjustments x WHERE x.tenant_id = tenant AND x.plan_version_id = ANY (doomed);
    DELETE FROM planning.plan_version_hierarchies x WHERE x.tenant_id = tenant AND x.plan_version_id = ANY (doomed);
    DELETE FROM planning.grid_load_failures x WHERE x.tenant_id = tenant AND x.plan_version_id = ANY (doomed);
    DELETE FROM forecasting.exports x WHERE x.tenant_id = tenant AND x.plan_version_id = ANY (doomed);
    DELETE FROM planning.plan_versions v WHERE v.tenant_id = tenant AND v.id = ANY (doomed);
    DELETE FROM forecasting.run_pins p
    WHERE p.tenant_id = tenant AND p.run_id = ANY (runs) AND NOT EXISTS (
        SELECT 1 FROM planning.plan_versions v WHERE v.tenant_id = tenant AND v.run_id = p.run_id
    );
    GET DIAGNOSTICS unpinned = ROW_COUNT;
    RETURN QUERY SELECT cardinality(doomed), past - cardinality(doomed), unpinned;
END
$$
"""  # noqa: S608

# The lock is the one the passes take: the command that makes a hold, or changes a period, returns once a
# pass that began
# before it has ended.
LOCK = "PERFORM pg_advisory_xact_lock(hashtextextended('forecasting.run_pins:' || NEW.tenant_id::text, 0));"
HOLD_WAITS = f"""
CREATE FUNCTION tenancy.retention_hold_waits() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog AS $$
BEGIN
    {LOCK}
    RETURN NEW;
END
$$
"""
PERIOD_CHANGED = f"""
CREATE FUNCTION billing.subscription_period_changed() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'INSERT' OR (NEW.plan, NEW.frozen_plan_years) IS DISTINCT FROM (OLD.plan, OLD.frozen_plan_years) THEN
        {LOCK}
        NEW.updated_at := clock_timestamp();
    ELSE
        NEW.updated_at := greatest(OLD.updated_at, NEW.updated_at);
    END IF;
    RETURN NEW;
END
$$
"""

ORIGIN = """
CREATE OR REPLACE FUNCTION planning.check_plan_version_origin() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.based_on IS NOT NULL OR to_jsonb(OLD) - 'based_on' IS DISTINCT FROM to_jsonb(NEW) - 'based_on'
       OR NOT EXISTS (
           SELECT 1 FROM planning.expired_plans e WHERE e.tenant_id = OLD.tenant_id AND e.plan_version_id = OLD.based_on
       ) THEN
        RAISE EXCEPTION 'what a plan version was made from never changes' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$
"""
ORIGIN_BEFORE = """
CREATE OR REPLACE FUNCTION planning.check_plan_version_origin() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'what a plan version was made from never changes' USING ERRCODE = 'check_violation';
END
$$
"""
LIFECYCLE = (
    "CREATE TRIGGER plan_versions_lifecycle BEFORE UPDATE ON planning.plan_versions "
    "FOR EACH ROW {when}EXECUTE FUNCTION planning.check_plan_version_move()"
)
CLOSED = "closed_at timestamptz CHECK (closed_at >= expired_at + interval '168 hours')"
FUNCTIONS = {
    "forecasting.expire_runs(integer, timestamptz)": "worker_rt",
    "planning.expire_frozen_plans(integer, timestamptz)": "worker_rt",
    "forecasting.runs_past_retention()": "api_rt",
    "planning.frozen_plans_past_retention()": "api_rt",
}


RECORDED = {
    "tenancy.retention_holds": "true",
    "billing.subscriptions": "frozen_plan_years IS NOT NULL",
    "forecasting.expired_runs": "true",
    "planning.expired_plans": "true",
}


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE billing.subscriptions ADD COLUMN frozen_plan_years smallint "
        "CONSTRAINT subscriptions_frozen_plan_years CHECK (frozen_plan_years BETWEEN 2 AND 100)"
    )
    op.execute(
        """
        CREATE TABLE tenancy.retention_holds (
            tenant_id uuid PRIMARY KEY REFERENCES tenancy.tenants (id),
            reference text NOT NULL CONSTRAINT retention_holds_reference
                CHECK (reference ~ '^[A-Za-z0-9][A-Za-z0-9._/#-]{0,99}$'),
            held_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE forecasting.expired_runs (
            tenant_id uuid NOT NULL,
            run_id uuid NOT NULL,
            expired_at timestamptz NOT NULL DEFAULT now(),
            {CLOSED},
            PRIMARY KEY (tenant_id, run_id)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE planning.expired_plans (
            tenant_id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            scope text NOT NULL,
            version integer NOT NULL,
            expired_at timestamptz NOT NULL DEFAULT now(),
            {CLOSED},
            PRIMARY KEY (tenant_id, plan_version_id),
            UNIQUE (tenant_id, scope, version)
        )
        """
    )
    for schema, table, item in (
        ("forecasting", "expired_runs", "run_id"),
        ("planning", "expired_plans", "plan_version_id"),
    ):
        op.execute(f"CREATE INDEX {table}_open ON {schema}.{table} (tenant_id, {item}) WHERE closed_at IS NULL")
    for schema, table in (
        ("tenancy", "retention_holds"),
        ("forecasting", "expired_runs"),
        ("planning", "expired_plans"),
    ):
        for statement in tenant_isolation_statements(table, schema=schema):
            op.execute(statement)
    # A deleted plan is looked up in both, by the rule and by the foreign keys.
    op.execute(
        "CREATE INDEX exports_of_plan ON forecasting.exports (tenant_id, plan_version_id) "
        "WHERE plan_version_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX plan_versions_based_on ON planning.plan_versions (tenant_id, based_on) WHERE based_on IS NOT NULL"
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON tenancy.retention_holds TO api_rt")
    op.execute("GRANT SELECT, UPDATE (closed_at) ON forecasting.expired_runs, planning.expired_plans TO worker_rt")
    op.execute("GRANT SELECT ON planning.expired_plans TO api_rt")

    op.execute(HOLD_WAITS)
    op.execute(
        "CREATE TRIGGER retention_hold_waits BEFORE INSERT ON tenancy.retention_holds "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.retention_hold_waits()"
    )
    op.execute(PERIOD_CHANGED)
    op.execute(
        "CREATE TRIGGER subscription_period_changed BEFORE INSERT OR UPDATE ON billing.subscriptions "
        "FOR EACH ROW EXECUTE FUNCTION billing.subscription_period_changed()"
    )
    op.execute(ORIGIN)
    op.execute("DROP TRIGGER plan_versions_lifecycle ON planning.plan_versions")
    # A change of `based_on` is judged by `plan_versions_origin` alone, which lets nothing else change with it.
    op.execute(LIFECYCLE.format(when="WHEN (OLD.based_on IS NOT DISTINCT FROM NEW.based_on) "))
    for function in (PLANS_PAST, RUNS_PAST, EXPIRE_RUNS, EXPIRE_PLANS):
        op.execute(function)
    for signature, role in FUNCTIONS.items():
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {role}")


def downgrade() -> None:
    # What these hold cannot be made again: without it, a hold or a contract's period is forgotten and files stay for
    # good. The owner sees every tenant's rows only while row-level security is not forced on it.
    for table, recorded in RECORDED.items():
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM {table} WHERE {recorded}) THEN "  # noqa: S608
            f"RAISE EXCEPTION '{table} has records that a downgrade would lose'; END IF; END $$"
        )
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute("DROP TRIGGER subscription_period_changed ON billing.subscriptions")
    op.execute("DROP FUNCTION billing.subscription_period_changed()")
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP TRIGGER plan_versions_lifecycle ON planning.plan_versions")
    op.execute(LIFECYCLE.format(when=""))
    op.execute(ORIGIN_BEFORE)
    op.execute("DROP INDEX planning.plan_versions_based_on")
    op.execute("DROP INDEX forecasting.exports_of_plan")
    op.execute("DROP TABLE planning.expired_plans")
    op.execute("DROP TABLE forecasting.expired_runs")
    op.execute("DROP TABLE tenancy.retention_holds")
    op.execute("DROP FUNCTION tenancy.retention_hold_waits()")
    op.execute("ALTER TABLE billing.subscriptions DROP COLUMN frozen_plan_years")
