"""audit: the append-only audit log (08-multi-tenancy-and-security §10; issue #10).

`audit.events` is a tenant table partitioned by month of `occurred_at`, with the months of five years and the
first and last partitions open-ended. So no job needs DDL rights to add months, an insert always has a
partition, and, with no default partition, PostgreSQL reads the newest events one month at a time.

`occurred_at` is the time of the insert, not of the transaction's start, so the events of one transaction keep
their order.

The runtimes may insert, the API may read, and nobody but the owner may update, delete or truncate. They hold
these grants on the table only, so a partition cannot be reached directly.

Revision ID: 4e9b6d20c7a5
Revises: 8c1f4b7d2e60
Create Date: 2026-12-12 05:00:00
"""

from collections.abc import Iterator, Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "4e9b6d20c7a5"
down_revision: str | Sequence[str] | None = "8c1f4b7d2e60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FIRST = (2026, 12)
MONTHS = 60
GRANTS = {"api_rt": "SELECT, INSERT", "worker_rt": "INSERT"}


def partitions() -> Iterator[tuple[str, str, str]]:
    """Each month's table name and bounds. UTC is written out: the bounds must not depend on the session."""
    year, month = FIRST
    for number in range(MONTHS):
        after = (year + month // 12, month % 12 + 1)
        start = "MINVALUE" if number == 0 else f"'{year}-{month:02d}-01 00:00:00+00'"
        end = "MAXVALUE" if number == MONTHS - 1 else f"'{after[0]}-{after[1]:02d}-01 00:00:00+00'"
        yield f"events_{year}_{month:02d}", start, end
        year, month = after


def upgrade() -> None:
    op.execute("CREATE SCHEMA audit")
    op.execute("GRANT USAGE ON SCHEMA audit TO api_rt, worker_rt")
    op.execute(
        """
        CREATE TABLE audit.events (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            actor_type text NOT NULL CHECK (actor_type IN ('user', 'system', 'operator')),
            actor_id text NOT NULL CHECK (actor_id <> ''),
            action text NOT NULL CHECK (action ~ '^[a-z_]+[.][a-z_]+$'),
            target_type text NOT NULL CHECK (target_type <> ''),
            target_id text NOT NULL CHECK (target_id <> ''),
            details jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(details) = 'object'),
            request_id text,
            trace_id text CHECK (trace_id ~ '^[0-9a-f]{32}$'),
            ip inet,
            user_agent text,
            PRIMARY KEY (tenant_id, occurred_at, id)
        ) PARTITION BY RANGE (occurred_at)
        """
    )
    # One index per filter of GET /v1/audit-events: without it, a rare value makes the query read the whole log.
    for name in ("target", "actor"):
        op.execute(f"CREATE INDEX ix_events_{name} ON audit.events (tenant_id, {name}_id, occurred_at, id)")
    op.execute("CREATE INDEX ix_events_action ON audit.events (tenant_id, action, occurred_at, id)")
    for statement in tenant_isolation_statements("events", schema="audit"):
        op.execute(statement)
    for name, start, end in partitions():
        op.execute(f"CREATE TABLE audit.{name} PARTITION OF audit.events FOR VALUES FROM ({start}) TO ({end})")
        for statement in tenant_isolation_statements(name, schema="audit"):
            op.execute(statement)
    for role, privileges in GRANTS.items():
        op.execute(f"GRANT {privileges} ON audit.events TO {role}")


def downgrade() -> None:
    op.execute("DROP TABLE audit.events")  # its partitions with it
    op.execute("DROP SCHEMA audit")
