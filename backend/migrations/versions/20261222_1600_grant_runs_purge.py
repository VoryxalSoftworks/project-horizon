"""The worker purges the records of expired tenant grants (issue #288, 08-multi-tenancy-and-security §4.1).

- `worker_rt` may delete from `platform.grant_runs`, in each tenant's context (forced RLS). A restrictive policy
  allows only rows whose grant has expired: a live one stays whatever a runtime does.
- An `AFTER INSERT` trigger writes the tenant's `('grant-runs-purge', 'grants')` row of `core.due_work`, due a day
  later, unless it is there. It is `SECURITY DEFINER`, with a fixed `search_path`, and writes only rows of that kind
  for the tenants of the inserted records, so the worker needs no grant on `core.due_work`, a table without RLS. A
  record of a tenant that is gone schedules nothing: `core.due_work` refers to the tenant, and the record must not
  fail. The tenant is read under RLS, in the context the record is written in.
- Records written before this migration are purged too: their tenant's next grant writes the row.

Revision ID: 6e3a9c5d7f18
Revises: a4d9c2e7f315
Create Date: 2026-12-22 16:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "6e3a9c5d7f18"
down_revision: str | Sequence[str] | None = "a4d9c2e7f315"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Read first, so the common case, a row already there, writes nothing.
DUE = """
CREATE FUNCTION platform.grant_runs_due() RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    SELECT DISTINCT i.tenant_id, 'grant-runs-purge', 'grants', now() + interval '1 day'
    FROM inserted i
    WHERE NOT EXISTS (
        SELECT 1 FROM core.due_work d
        WHERE d.tenant_id = i.tenant_id AND d.kind = 'grant-runs-purge' AND d.item_id = 'grants'
    )
    AND EXISTS (SELECT 1 FROM tenancy.tenants t WHERE t.id = i.tenant_id)
    ON CONFLICT (tenant_id, kind, item_id) DO NOTHING;
    RETURN NULL;
END
$$
"""


def upgrade() -> None:
    # First, outside the revision's transaction: if the build fails, nothing else of the revision is there, and
    # running it again replaces the invalid index it left. The purge reads each tenant's oldest records.
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS platform.grant_runs_expiry")
        op.execute("CREATE INDEX CONCURRENTLY grant_runs_expiry ON platform.grant_runs (tenant_id, expires_at)")
    op.execute(DUE)
    op.execute("REVOKE ALL ON FUNCTION platform.grant_runs_due() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER grant_runs_due AFTER INSERT ON platform.grant_runs "
        "REFERENCING NEW TABLE AS inserted FOR EACH STATEMENT EXECUTE FUNCTION platform.grant_runs_due()"
    )
    op.execute(
        "CREATE POLICY delete_expired ON platform.grant_runs AS RESTRICTIVE FOR DELETE USING (expires_at < now())"
    )
    op.execute("GRANT DELETE ON platform.grant_runs TO worker_rt")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS platform.grant_runs_expiry")
    op.execute("REVOKE DELETE ON platform.grant_runs FROM worker_rt")
    op.execute("DROP POLICY delete_expired ON platform.grant_runs")
    op.execute("DROP TRIGGER grant_runs_due ON platform.grant_runs")
    op.execute("DROP FUNCTION platform.grant_runs_due()")
    op.execute("DELETE FROM core.due_work WHERE kind = 'grant-runs-purge'")
