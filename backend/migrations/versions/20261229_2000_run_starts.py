"""forecasting: the runs a tenant asked for, so that its runs at once can be counted (issue #284).

`forecasting.run_starts` has a row for each start, written by the API or the scheduler in the transaction that starts
the workflow. The worker registers the run in `forecasting.runs` later, and from then on the run's own status says
whether it is over. `ended_at` is only for a run that failed before it was registered. A start deletes the tenant's rows
older than two days, so the table stays small.

It only adds. Runs in progress when it is applied are counted by their rows in `forecasting.runs`.

Revision ID: 6d2f8b4c1e97
Revises: c3f81d6a9e27
Create Date: 2026-12-29 20:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "6d2f8b4c1e97"
down_revision: str | Sequence[str] | None = "c3f81d6a9e27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE forecasting.run_starts (
            tenant_id uuid NOT NULL,
            run_id uuid NOT NULL,           -- no reference: the worker registers the run later, or never
            requested_at timestamptz NOT NULL DEFAULT now(),
            ended_at timestamptz,
            PRIMARY KEY (tenant_id, run_id)
        )
        """
    )
    for statement in tenant_isolation_statements("run_starts", schema="forecasting"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT, DELETE ON forecasting.run_starts TO api_rt")
    op.execute("GRANT SELECT, INSERT, UPDATE (ended_at) ON forecasting.run_starts TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE forecasting.run_starts")
