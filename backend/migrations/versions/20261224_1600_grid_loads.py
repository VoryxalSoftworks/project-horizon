"""planning: what the grid has in ClickHouse (issue #414, 02-data-platform §4.3).

`planning.grid_loads`: the forecast runs and hierarchy versions whose rows are loaded and checked. The worker that
loads them writes it, and reads which run and hierarchy versions a plan version has; the API reads it before a query.
`planning.grid_load_failures`: the last load of a plan version that failed for good, so that queries do not start it
again and again.

Revision ID: 8d3f6b2e9a71
Revises: 5a1c8e3d7b46
Create Date: 2026-12-24 16:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "8d3f6b2e9a71"
down_revision: str | Sequence[str] | None = "5a1c8e3d7b46"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE planning.grid_loads (
            tenant_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('run', 'hierarchy')),
            target_id uuid NOT NULL,
            rows bigint NOT NULL CHECK (rows >= 0),
            first_period date,
            periods integer CHECK (periods >= 1),
            bucket text CHECK (bucket IN ('day', 'week', 'month')),
            loaded_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, kind, target_id),
            CHECK ((kind = 'run') = (num_nonnulls(first_period, periods, bucket) = 3)),
            CHECK ((kind = 'hierarchy') = (num_nonnulls(first_period, periods, bucket) = 0))
        )
        """
    )
    op.execute(
        """
        CREATE TABLE planning.grid_load_failures (
            tenant_id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            code text NOT NULL,
            failed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, plan_version_id),
            FOREIGN KEY (tenant_id, plan_version_id) REFERENCES planning.plan_versions (tenant_id, id)
        )
        """
    )
    for table in ("grid_loads", "grid_load_failures"):
        for statement in tenant_isolation_statements(table, schema="planning"):
            op.execute(statement)
    op.execute("GRANT USAGE ON SCHEMA planning TO worker_rt")
    op.execute("GRANT SELECT ON planning.plan_versions, planning.plan_version_hierarchies TO worker_rt")
    op.execute("GRANT SELECT, INSERT ON planning.grid_loads TO worker_rt")
    op.execute("GRANT SELECT, INSERT ON planning.grid_load_failures TO worker_rt")
    op.execute("GRANT UPDATE (code, failed_at) ON planning.grid_load_failures TO worker_rt")
    op.execute("GRANT SELECT ON planning.grid_loads, planning.grid_load_failures TO api_rt")


def downgrade() -> None:
    op.execute("DROP TABLE planning.grid_load_failures")
    op.execute("DROP TABLE planning.grid_loads")
    op.execute("REVOKE SELECT ON planning.plan_versions, planning.plan_version_hierarchies FROM worker_rt")
    op.execute("REVOKE USAGE ON SCHEMA planning FROM worker_rt")
