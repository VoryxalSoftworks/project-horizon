"""tenancy: close a tenant with a waiting period before erasure (issue #461, ADR-0026)

- `tenancy.closings` has a row per closing of a tenant. `offboard_rt`, which only operator commands use, inserts one
  and may mark it reopened, nothing else. Triggers write every time in it with the database's clock: the earliest
  erasure is 14 days after the closing, and no statement can name another date. The days are counted in hours, since a
  session's time zone can make a calendar day shorter, and from the statement, since a transaction can be left open.
- The same triggers move the tenant between `active` and `closing`, so a waiting period never runs for a tenant that
  is still open, and no role needs `UPDATE` on `tenancy.tenants`. They are `SECURITY DEFINER` and write only the
  tenant of the row, which row-level security has accepted.
- `core.due_work.held_until`: the scheduler puts off the work of a tenant that is not active. Reopening clears it.
- `ingest_rt` reads the status of the bound tenant, to refuse a closed tenant's Bridge Agents.

Revision ID: 5d0f8b2e7a13
Revises: 9d3b7f1c5e28
Create Date: 2026-12-25 21:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5d0f8b2e7a13"
down_revision: str | Sequence[str] | None = "9d3b7f1c5e28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FUNCTIONS = (
    """
    CREATE FUNCTION tenancy.closing_times() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            NEW.closed_at := clock_timestamp();
            NEW.erase_after := NEW.closed_at + interval '336 hours';
            NEW.reopened_at := NULL;
            RETURN NEW;
        END IF;
        IF OLD.reopened_at IS NOT NULL THEN
            RAISE EXCEPTION 'a closing is reopened once' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.reopened_at IS NULL OR (NEW.tenant_id, NEW.id, NEW.reference, NEW.closed_at, NEW.erase_after)
           IS DISTINCT FROM (OLD.tenant_id, OLD.id, OLD.reference, OLD.closed_at, OLD.erase_after) THEN
            RAISE EXCEPTION 'a closing changes only by being reopened' USING ERRCODE = 'check_violation';
        END IF;
        NEW.reopened_at := clock_timestamp();
        RETURN NEW;
    END
    $$
    """,
    """
    CREATE FUNCTION tenancy.closing_status() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path = pg_catalog AS $$
    DECLARE
        was text := CASE TG_OP WHEN 'INSERT' THEN 'active' ELSE 'closing' END;
        becomes text := CASE TG_OP WHEN 'INSERT' THEN 'closing' ELSE 'active' END;
    BEGIN
        UPDATE tenancy.tenants SET status = becomes WHERE id = NEW.tenant_id AND status = was;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'the tenant is not %', was USING ERRCODE = 'check_violation';
        END IF;
        IF TG_OP = 'UPDATE' THEN
            UPDATE core.due_work SET held_until = NULL WHERE tenant_id = NEW.tenant_id;
        END IF;
        RETURN NULL;
    END
    $$
    """,
)


def upgrade() -> None:
    op.execute("ALTER TABLE tenancy.tenants DROP CONSTRAINT tenants_status")
    op.execute(
        "ALTER TABLE tenancy.tenants ADD CONSTRAINT tenants_status CHECK (status IN ('active', 'suspended', 'closing'))"
    )
    op.execute("ALTER TABLE core.due_work ADD COLUMN held_until timestamptz")
    op.execute("GRANT SELECT (held_until), UPDATE (held_until) ON core.due_work TO api_rt")
    op.execute(
        """
        CREATE TABLE tenancy.closings (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            reference text NOT NULL CONSTRAINT closings_reference
                CHECK (reference ~ '^[A-Za-z0-9][A-Za-z0-9._/#-]{0,99}$'),
            closed_at timestamptz NOT NULL,
            erase_after timestamptz NOT NULL,
            reopened_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            CONSTRAINT closings_waiting_period CHECK (erase_after >= closed_at + interval '336 hours')
        )
        """
    )
    op.execute("CREATE UNIQUE INDEX closings_one_open ON tenancy.closings (tenant_id) WHERE reopened_at IS NULL")
    for statement in tenant_isolation_statements("closings", schema="tenancy"):
        op.execute(statement)
    for function in FUNCTIONS:
        op.execute(function)
    op.execute("REVOKE EXECUTE ON FUNCTION tenancy.closing_status() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER closing_times BEFORE INSERT OR UPDATE ON tenancy.closings "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.closing_times()"
    )
    op.execute(
        "CREATE TRIGGER closing_status AFTER INSERT OR UPDATE ON tenancy.closings "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.closing_status()"
    )
    op.execute("GRANT USAGE ON SCHEMA tenancy, audit TO offboard_rt")
    op.execute("GRANT SELECT ON tenancy.tenants, tenancy.closings TO offboard_rt")
    op.execute("GRANT INSERT (tenant_id, id, reference), UPDATE (reopened_at) ON tenancy.closings TO offboard_rt")
    op.execute("GRANT INSERT ON audit.events TO offboard_rt")
    op.execute("GRANT USAGE ON SCHEMA tenancy TO ingest_rt")
    op.execute("GRANT SELECT (id, status) ON tenancy.tenants TO ingest_rt")


def downgrade() -> None:
    op.execute("REVOKE SELECT (id, status) ON tenancy.tenants FROM ingest_rt")
    op.execute("REVOKE USAGE ON SCHEMA tenancy FROM ingest_rt")
    op.execute("REVOKE INSERT ON audit.events FROM offboard_rt")
    op.execute("DROP TABLE tenancy.closings")
    op.execute("DROP FUNCTION tenancy.closing_status()")
    op.execute("DROP FUNCTION tenancy.closing_times()")
    op.execute("REVOKE SELECT ON tenancy.tenants FROM offboard_rt")
    op.execute("REVOKE USAGE ON SCHEMA tenancy, audit FROM offboard_rt")
    op.execute("ALTER TABLE core.due_work DROP COLUMN held_until")
    op.execute("ALTER TABLE tenancy.tenants DROP CONSTRAINT tenants_status")
    op.execute("ALTER TABLE tenancy.tenants ADD CONSTRAINT tenants_status CHECK (status IN ('active', 'suspended'))")
