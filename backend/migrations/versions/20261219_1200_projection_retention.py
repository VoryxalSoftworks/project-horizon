"""Projection retention (issue #281, 02-data-platform §4.4).

- `forecasting.pruned_projections`: the runs whose ClickHouse projections the retention pass deleted, when. A
  pruned run is never pruned again, and a re-drive refuses it. A tenant table under forced RLS: the worker inserts
  and reads it, the API (and the operator commands, which run as its role) reads it.

The weekly pass is a `projection-retention` row of `core.due_work` per tenant, written by `admin create-tenant`
and `admin projection-retention-enroll`.

Revision ID: c4e8a1f6b392
Revises: b7d41e9c2a65
Create Date: 2026-12-19 12:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "c4e8a1f6b392"
down_revision: str | Sequence[str] | None = "b7d41e9c2a65"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE forecasting.pruned_projections (
            tenant_id uuid NOT NULL,
            run_id uuid NOT NULL,
            pruned_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, run_id),
            FOREIGN KEY (tenant_id, run_id) REFERENCES forecasting.runs (tenant_id, id)
        )
        """
    )
    for statement in tenant_isolation_statements("pruned_projections", schema="forecasting"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT ON forecasting.pruned_projections TO worker_rt")
    op.execute("GRANT SELECT ON forecasting.pruned_projections TO api_rt")


def downgrade() -> None:
    op.execute("DROP TABLE forecasting.pruned_projections")
