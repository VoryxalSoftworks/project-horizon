"""Retention of demand snapshots (issue #218, 02-data-platform §6).

- `ingestion.remove_demand_snapshots(grain, keep, max_removed)`: removes, in the caller's tenant, the versions of
  one grain older than the newest `keep` (at least 26) that no forecast run references, with their files' rows
  and readiness numbers. It returns each removed version with the object keys that no remaining snapshot lists,
  for the caller to delete from the lake.
  - `SECURITY DEFINER`, owned by the migration owner: the retention rule lives here, not in the caller. The
    runtime roles still hold no `UPDATE` or `DELETE` on the snapshot tables, and only `worker_rt` may execute it,
    so a worker can apply this rule and nothing else.
  - It reads the caller's tenant from the bound setting, refuses to run without one, and names it in every
    statement. It also refuses to run when its owner is a superuser or `BYPASSRLS`, which forced RLS would not
    bind. It takes the grain's lock itself, the one a commit takes.
  - `forecasting.runs` gets a foreign key to the snapshot it names: a run registered while the function removes
    that snapshot makes one of the two fail, never both succeed.
  - A table that starts to reference a demand snapshot (a published plan, say) must be added to `referenced`
    here. A test fails when a new `snapshot_id` column or foreign key appears without it.
- `ingestion.retention_sweeps`: per tenant, when the lake was last swept for files that no snapshot lists.

Revision ID: 7d2f9a4c6e81
Revises: 6f3c1a9e4b28
Create Date: 2026-12-16 12:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "7d2f9a4c6e81"
down_revision: str | Sequence[str] | None = "6f3c1a9e4b28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The function refuses to keep fewer than 26 versions (02-data-platform §6).
FUNCTION = """
CREATE FUNCTION ingestion.remove_demand_snapshots(grain jsonb, keep integer, max_removed integer)
RETURNS TABLE (snapshot_id uuid, version integer, object_keys text[])
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
    newest integer;
    doomed uuid[];
BEGIN
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'no tenant is bound' USING ERRCODE = '42501';
    END IF;
    -- RLS binds the owner only while it is neither a superuser nor BYPASSRLS: refuse to run otherwise.
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the owner of this function must be bound by row-level security' USING ERRCODE = '42501';
    END IF;
    IF keep IS NULL OR keep < 26 THEN
        RAISE EXCEPTION 'keep must be at least 26' USING ERRCODE = '22023';
    END IF;
    IF max_removed IS NULL OR max_removed NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'max_removed must be between 1 and 100' USING ERRCODE = '22023';
    END IF;
    IF jsonb_typeof(grain -> 'keys') IS DISTINCT FROM 'array'
       OR jsonb_typeof(grain -> 'bucket') IS DISTINCT FROM 'string' THEN
        RAISE EXCEPTION 'grain must have keys and a bucket' USING ERRCODE = '22023';
    END IF;
    -- The grain's lock, the one a commit takes (snapshot_tables.lock_grain builds the same key).
    PERFORM pg_advisory_xact_lock(hashtextextended(
        'ingestion.demand_snapshots:' || tenant::text || ':' || (grain ->> 'bucket') || ':'
        || coalesce(
            (SELECT string_agg(k, ',' ORDER BY k COLLATE "C") FROM jsonb_array_elements_text(grain -> 'keys') k), ''
        ),
        0));
    SELECT max(s.version) INTO newest
    FROM ingestion.demand_snapshots s WHERE s.tenant_id = tenant AND s.grain = remove_demand_snapshots.grain;
    IF newest IS NULL OR newest <= keep THEN
        RETURN;
    END IF;
    SELECT array_agg(x.id) INTO doomed
    FROM (
        SELECT s.id
        FROM ingestion.demand_snapshots s
        WHERE s.tenant_id = tenant
          AND s.grain = remove_demand_snapshots.grain
          AND s.version <= newest - keep
          AND NOT EXISTS (  -- referenced: kept for as long as the reference (and the foreign key holds it)
              SELECT 1 FROM forecasting.runs r WHERE r.tenant_id = tenant AND r.snapshot_id = s.id
          )
        ORDER BY s.version
        LIMIT max_removed
    ) x;
    IF doomed IS NULL THEN
        RETURN;
    END IF;

    RETURN QUERY
    SELECT s.id, s.version, coalesce(
        (SELECT array_agg(DISTINCT f.object_key ORDER BY f.object_key)
         FROM ingestion.demand_snapshot_files f
         WHERE f.tenant_id = tenant AND f.snapshot_id = s.id
           AND NOT EXISTS (  -- a file a remaining snapshot lists stays
               SELECT 1 FROM ingestion.demand_snapshot_files g
               WHERE g.tenant_id = tenant AND g.object_key = f.object_key
                 AND NOT (g.snapshot_id = ANY (doomed))
           )),
        '{}'::text[])
    FROM ingestion.demand_snapshots s
    WHERE s.tenant_id = tenant AND s.id = ANY (doomed)
    ORDER BY s.version;

    DELETE FROM ingestion.dq_readiness q WHERE q.tenant_id = tenant AND q.snapshot_id = ANY (doomed);
    DELETE FROM ingestion.demand_snapshot_files f WHERE f.tenant_id = tenant AND f.snapshot_id = ANY (doomed);
    -- A run registered on one of them meanwhile holds its row (foreign key): this fails, and a retry keeps it.
    DELETE FROM ingestion.demand_snapshots s WHERE s.tenant_id = tenant AND s.id = ANY (doomed);
END
$$
"""


def upgrade() -> None:
    # The function asks, per old version, whether a run references it.
    op.execute("CREATE INDEX ix_runs_snapshot ON forecasting.runs (tenant_id, snapshot_id)")
    # A run holds its snapshot: one registered while the retention removes it makes one of the two fail.
    op.execute(
        "ALTER TABLE forecasting.runs ADD CONSTRAINT runs_snapshot_fkey FOREIGN KEY (tenant_id, snapshot_id) "
        "REFERENCES ingestion.demand_snapshots (tenant_id, id) NOT VALID"
    )
    op.execute("ALTER TABLE forecasting.runs VALIDATE CONSTRAINT runs_snapshot_fkey")
    op.execute(FUNCTION)
    op.execute("REVOKE ALL ON FUNCTION ingestion.remove_demand_snapshots(jsonb, integer, integer) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION ingestion.remove_demand_snapshots(jsonb, integer, integer) TO worker_rt")
    op.execute(
        """
        CREATE TABLE ingestion.retention_sweeps (
            tenant_id uuid NOT NULL PRIMARY KEY,
            swept_at timestamptz NOT NULL
        )
        """
    )
    for statement in tenant_isolation_statements("retention_sweeps", schema="ingestion"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT, UPDATE ON ingestion.retention_sweeps TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE ingestion.retention_sweeps")
    op.execute("DROP FUNCTION ingestion.remove_demand_snapshots(jsonb, integer, integer)")
    op.execute("ALTER TABLE forecasting.runs DROP CONSTRAINT runs_snapshot_fkey")
    op.execute("DROP INDEX forecasting.ix_runs_snapshot")
