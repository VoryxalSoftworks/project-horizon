"""Retention of inventory snapshots (issue #301, 02-data-platform §2.5, §6).

`ingestion.remove_inventory_snapshots(grain, keep, max_removed)` does for inventory snapshots what
`remove_demand_snapshots` (migration 7d2f9a4c6e81) does for demand ones, with the same safeguards: `SECURITY
DEFINER`, a fixed `search_path`, only `worker_rt` may execute it, it refuses to run without a bound tenant or with an
owner that row-level security does not bind, it keeps at least the newest 26 versions, and it takes the grain's lock,
the one a commit takes. It returns each removed version with the object keys that no remaining snapshot lists.

No table references an inventory snapshot but its own files, so the function checks no reference. One that starts to
(a run's inventory snapshot or a published plan, say) must be added here, with a foreign key. A test fails when a new
`snapshot_id` column or foreign key appears without it.

Revision ID: a4d9c2e7f315
Revises: 5c8e1f3a7b92
Create Date: 2026-12-22 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a4d9c2e7f315"
down_revision: str | Sequence[str] | None = "5c8e1f3a7b92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SIGNATURE = "ingestion.remove_inventory_snapshots(jsonb, integer, integer)"
# The function refuses to keep fewer than 26 versions (02-data-platform §6).
FUNCTION = """
CREATE FUNCTION ingestion.remove_inventory_snapshots(grain jsonb, keep integer, max_removed integer)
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
        ORDER BY s.version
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
        '{}'::text[])
    FROM ingestion.inventory_snapshots s
    WHERE s.tenant_id = tenant AND s.id = ANY (doomed)
    ORDER BY s.version;

    DELETE FROM ingestion.inventory_snapshot_files f WHERE f.tenant_id = tenant AND f.snapshot_id = ANY (doomed);
    DELETE FROM ingestion.inventory_snapshots s WHERE s.tenant_id = tenant AND s.id = ANY (doomed);
END
$$
"""


def upgrade() -> None:
    op.execute(FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO worker_rt")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {SIGNATURE}")
