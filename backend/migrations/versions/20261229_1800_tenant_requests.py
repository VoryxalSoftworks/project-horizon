"""platform: requests for a tenant, which the console records and the provisioner carries out (issue #550, ADR-0031).

- `tenancy.tenant_requests` holds a slug, a name, who asked and how it went. It is no tenant's table: no tenant exists
  when a row is made. It has no `tenant_id`; the slug, which is unique, leads to the tenant.
- `console_rt` inserts a request and reads them all. It cannot say how one went, change it or delete it.
- `provision_rt`, new, reads the requests, writes how each went, and deletes those that ended 90 days ago. It inserts
  the tenant, its first audit events and the rows of `core.due_work` that enrol it.
- `made_tenant` is written in the transaction that makes the tenant. The provisioner goes on with a tenant that exists
  only when a request made it, so a request can touch no other.
- A trigger lets at most 20 requests wait, whoever inserts one.
- Row-level security is forced and has a policy for each of these, so no other role sees a row, whatever is granted.

Revision ID: 4b9e7d1c6a52
Revises: 9b4e7d2c6a15
Create Date: 2026-12-29 18:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4b9e7d1c6a52"
down_revision: str | Sequence[str] | None = "9b4e7d2c6a15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICIES = (
    ("console_reads", "FOR SELECT TO console_rt USING (true)"),
    ("console_asks", "FOR INSERT TO console_rt WITH CHECK (state = 'waiting' AND attempts = 0)"),
    ("provisioner_reads", "FOR SELECT TO provision_rt USING (true)"),
    ("provisioner_writes", "FOR UPDATE TO provision_rt USING (ended_at IS NULL) WITH CHECK (true)"),
    ("provisioner_forgets", "FOR DELETE TO provision_rt USING (ended_at < now() - interval '90 days')"),
)

# The lock is the one of `lock_requests`: inserts at once are counted one after another.
CAP = """
CREATE FUNCTION tenancy.cap_tenant_requests() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('tenancy.tenant_requests'));
    IF (SELECT count(*) FROM tenancy.tenant_requests WHERE ended_at IS NULL) >= 20 THEN
        RAISE EXCEPTION 'too many requests for tenants wait' USING ERRCODE = 'program_limit_exceeded';
    END IF;
    RETURN NEW;
END $$
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE tenancy.tenant_requests (
            id uuid PRIMARY KEY,
            slug text NOT NULL CONSTRAINT tenant_requests_slug_format CHECK (slug ~ '^[a-z][a-z0-9-]{2,39}$'),
            name text NOT NULL CONSTRAINT tenant_requests_name_length CHECK (char_length(name) BETWEEN 1 AND 200),
            requested_by text NOT NULL
                CONSTRAINT tenant_requests_requested_by_length CHECK (char_length(requested_by) BETWEEN 1 AND 255),
            requested_at timestamptz NOT NULL DEFAULT now(),
            state text NOT NULL DEFAULT 'waiting'
                CONSTRAINT tenant_requests_state CHECK (state IN ('waiting', 'creating', 'done', 'failed')),
            reason text CONSTRAINT tenant_requests_reason CHECK (reason ~ '^[a-z_]{1,60}$'),
            attempts smallint NOT NULL DEFAULT 0 CONSTRAINT tenant_requests_attempts CHECK (attempts >= 0),
            next_attempt_at timestamptz NOT NULL DEFAULT now(),
            leased_until timestamptz,
            first_attempt_at timestamptz,
            made_tenant boolean NOT NULL DEFAULT false,
            ended_at timestamptz,
            CONSTRAINT tenant_requests_ended CHECK ((state IN ('done', 'failed')) = (ended_at IS NOT NULL)),
            CONSTRAINT tenant_requests_leased CHECK ((state = 'creating') = (leased_until IS NOT NULL)),
            CONSTRAINT tenant_requests_failed_why CHECK (state <> 'failed' OR reason IS NOT NULL)
        )
        """
    )
    # One open request for a slug, whatever the console does. It is also the index of the provisioner's look for work.
    op.execute("CREATE UNIQUE INDEX tenant_requests_open ON tenancy.tenant_requests (slug) WHERE ended_at IS NULL")
    op.execute("CREATE INDEX tenant_requests_by_slug ON tenancy.tenant_requests (slug, id)")
    op.execute("CREATE INDEX tenant_requests_ended ON tenancy.tenant_requests (ended_at) WHERE ended_at IS NOT NULL")
    op.execute("ALTER TABLE tenancy.tenant_requests ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenancy.tenant_requests FORCE ROW LEVEL SECURITY")
    for name, rule in POLICIES:
        op.execute(f"CREATE POLICY {name} ON tenancy.tenant_requests {rule}")
    op.execute(CAP)
    op.execute(
        "CREATE TRIGGER tenant_requests_cap BEFORE INSERT ON tenancy.tenant_requests "
        "FOR EACH ROW EXECUTE FUNCTION tenancy.cap_tenant_requests()"
    )
    op.execute("GRANT SELECT, INSERT (id, slug, name, requested_by) ON tenancy.tenant_requests TO console_rt")

    op.execute("GRANT USAGE ON SCHEMA tenancy, audit, core TO provision_rt")
    op.execute("GRANT SELECT, DELETE ON tenancy.tenant_requests TO provision_rt")
    op.execute(
        "GRANT UPDATE (state, reason, attempts, next_attempt_at, leased_until, ended_at, first_attempt_at, "
        "made_tenant) "
        "ON tenancy.tenant_requests TO provision_rt"
    )
    op.execute("GRANT SELECT, INSERT ON tenancy.tenants TO provision_rt")  # one tenant at a time: tenant_isolation
    op.execute("GRANT INSERT ON audit.events TO provision_rt")
    op.execute(
        "GRANT SELECT (tenant_id, kind, item_id), INSERT (tenant_id, kind, item_id, due_at) "
        "ON core.due_work TO provision_rt"  # and no UPDATE: the table is of all tenants
    )


def downgrade() -> None:
    op.execute(
        "REVOKE SELECT (tenant_id, kind, item_id), INSERT (tenant_id, kind, item_id, due_at) "
        "ON core.due_work FROM provision_rt"
    )
    op.execute("REVOKE INSERT ON audit.events FROM provision_rt")
    op.execute("REVOKE SELECT, INSERT ON tenancy.tenants FROM provision_rt")
    op.execute("DROP TABLE tenancy.tenant_requests")
    op.execute("DROP FUNCTION tenancy.cap_tenant_requests()")
    op.execute("REVOKE USAGE ON SCHEMA tenancy, audit, core FROM provision_rt")
