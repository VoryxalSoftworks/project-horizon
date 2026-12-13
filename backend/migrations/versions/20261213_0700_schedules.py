"""Scheduled tenant starts (ADR-0020, issue #270).

- `forecasting.run_schedules`: a tenant's forecast run schedule per scope: when (daily or weekly, a local time
  and an IANA time zone) and whether it is paused. Each start repeats the scope's published run (its
  configuration, horizon and grain) on the latest snapshot of that grain. A tenant table under forced RLS. Only
  the API writes it, from a verified tenant context. The scheduler runs as the API's role and reads it in the
  tenant's context.
- `core.due_work`: what is due, across tenants. It holds ids, times and a count only (tenant, kind, item, due
  time, lease, failed attempts) and has no RLS, because the scheduler finds due work across tenants. The RLS
  guard exempts it by name for as long as its columns are exactly these. A row starts nothing by itself: the
  scheduler reads the item under its tenant's RLS before it starts anything. New kinds name items by opaque ids.

Revision ID: 9e3c1a7b5d20
Revises: c3a9d5e7f214
Create Date: 2026-12-13 07:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9e3c1a7b5d20"
down_revision: str | Sequence[str] | None = "c3a9d5e7f214"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE forecasting.run_schedules (
            tenant_id uuid NOT NULL,
            scope text NOT NULL CHECK (scope ~ '^[a-z][a-z0-9_-]{0,63}$'),
            every text NOT NULL CHECK (every IN ('daily', 'weekly')),
            weekday smallint CHECK (weekday BETWEEN 0 AND 6),
            at_time time NOT NULL,
            time_zone text NOT NULL CHECK (length(time_zone) BETWEEN 1 AND 64),
            paused boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, scope),
            CHECK ((every = 'weekly') = (weekday IS NOT NULL))
        )
        """
    )
    for statement in tenant_isolation_statements("run_schedules", schema="forecasting"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON forecasting.run_schedules TO api_rt")

    op.execute(
        """
        CREATE TABLE core.due_work (
            tenant_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind ~ '^[a-z][a-z0-9-]{0,62}$'),
            item_id text NOT NULL CHECK (item_id ~ '^[A-Za-z0-9._-]{1,128}$'),
            due_at timestamptz NOT NULL,
            leased_until timestamptz,
            attempts smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            PRIMARY KEY (tenant_id, kind, item_id)
        )
        """
    )
    # The scheduler takes the oldest due rows first.
    op.execute("CREATE INDEX due_work_due ON core.due_work (due_at)")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON core.due_work TO api_rt")


def downgrade() -> None:
    op.execute("DROP TABLE core.due_work")
    op.execute("DROP TABLE forecasting.run_schedules")
