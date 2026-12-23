"""A forecast run may have an inventory snapshot (issue #353, 04-forecasting-engine §12.1, 02-data-platform §2.5).

`forecasting.runs.inventory_snapshot_id` names it; null for a run without one, as every earlier run. The foreign key
holds the snapshot, and `ingestion.remove_inventory_snapshots` (migration a4d9c2e7f315) now keeps a version that a run
references, as `remove_demand_snapshots` does.

The downgrade stops while a run has an inventory snapshot: without the column nobody could say what it was made from.

Revision ID: 7e2c9b4d1f58
Revises: 4b8e1d6f2a97
Create Date: 2026-12-23 01:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "7e2c9b4d1f58"
down_revision: str | Sequence[str] | None = "4b8e1d6f2a97"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UNREFERENCED = """          AND NOT EXISTS (  -- referenced: kept as long as the reference, as the foreign key asks
              SELECT 1 FROM forecasting.runs r WHERE r.tenant_id = tenant AND r.inventory_snapshot_id = s.id
          )
"""
# The function of migration a4d9c2e7f315, with a place for the check. Replacing it keeps its owner and its grants.
FUNCTION = """
CREATE OR REPLACE FUNCTION ingestion.remove_inventory_snapshots(grain jsonb, keep integer, max_removed integer)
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
        'ingestion.inventory_snapshots:' || tenant::text || ':' || (grain ->> 'bucket') || ':'
        || coalesce(
            (SELECT string_agg(k, ',' ORDER BY k COLLATE "C") FROM jsonb_array_elements_text(grain -> 'keys') k), ''
        ),
        0));
    SELECT max(s.version) INTO newest
    FROM ingestion.inventory_snapshots s WHERE s.tenant_id = tenant AND s.grain = remove_inventory_snapshots.grain;
    IF newest IS NULL OR newest <= keep THEN
        RETURN;
    END IF;
    SELECT array_agg(x.id) INTO doomed
    FROM (
        SELECT s.id
        FROM ingestion.inventory_snapshots s
        WHERE s.tenant_id = tenant
          AND s.grain = remove_inventory_snapshots.grain
          AND s.version <= newest - keep
{unreferenced}        ORDER BY s.version
        LIMIT max_removed
    ) x;
    IF doomed IS NULL THEN
        RETURN;
    END IF;

    RETURN QUERY
    SELECT s.id, s.version, coalesce(
        (SELECT array_agg(DISTINCT f.object_key ORDER BY f.object_key)
         FROM ingestion.inventory_snapshot_files f
         WHERE f.tenant_id = tenant AND f.snapshot_id = s.id
           AND NOT EXISTS (  -- a file a remaining snapshot lists stays
               SELECT 1 FROM ingestion.inventory_snapshot_files g
               WHERE g.tenant_id = tenant AND g.object_key = f.object_key
                 AND NOT (g.snapshot_id = ANY (doomed))
           )),
        '{{}}'::text[])
    FROM ingestion.inventory_snapshots s
    WHERE s.tenant_id = tenant AND s.id = ANY (doomed)
    ORDER BY s.version;

    DELETE FROM ingestion.inventory_snapshot_files f WHERE f.tenant_id = tenant AND f.snapshot_id = ANY (doomed);
    DELETE FROM ingestion.inventory_snapshots s WHERE s.tenant_id = tenant AND s.id = ANY (doomed);
END
$$
"""


def upgrade() -> None:
    op.execute("ALTER TABLE forecasting.runs ADD COLUMN inventory_snapshot_id uuid")
    # The function asks, per old version, whether a run references it. Most runs have none.
    op.execute(
        "CREATE INDEX ix_runs_inventory_snapshot ON forecasting.runs (tenant_id, inventory_snapshot_id) "
        "WHERE inventory_snapshot_id IS NOT NULL"
    )
    # A run holds its snapshot: one registered while the retention removes it makes one of the two fail.
    op.execute(
        "ALTER TABLE forecasting.runs ADD CONSTRAINT runs_inventory_snapshot_fkey "
        "FOREIGN KEY (tenant_id, inventory_snapshot_id) REFERENCES ingestion.inventory_snapshots (tenant_id, id)"
    )
    op.execute(FUNCTION.format(unreferenced=UNREFERENCED))


def downgrade() -> None:
    # A constraint sees the rows of every tenant, which row-level security hides from the owner.
    op.execute("ALTER TABLE forecasting.runs ADD CONSTRAINT runs_downgrade_check CHECK (inventory_snapshot_id IS NULL)")
    op.execute("ALTER TABLE forecasting.runs DROP CONSTRAINT runs_downgrade_check")
    op.execute(FUNCTION.format(unreferenced=""))
    op.execute("ALTER TABLE forecasting.runs DROP CONSTRAINT runs_inventory_snapshot_fkey")
    op.execute("DROP INDEX forecasting.ix_runs_inventory_snapshot")
    op.execute("ALTER TABLE forecasting.runs DROP COLUMN inventory_snapshot_id")
