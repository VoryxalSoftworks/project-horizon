"""forecasting: the serving projections of each run, loaded into ClickHouse (#18).

- `forecasting.run_projections`: one row per run whose forecast, and its snapshot's demand history, are loaded
  into ClickHouse and checked there. Publication waits for it (04-forecasting-engine §12.1). Written once by the
  worker; read by the API.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "c3a9d5e7f214"
down_revision: str | Sequence[str] | None = "4b8e2f6a9d17"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {"api_rt": "SELECT", "worker_rt": "SELECT, INSERT"}


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE forecasting.run_projections (
            tenant_id uuid NOT NULL,
            run_id uuid NOT NULL,
            forecast_rows bigint NOT NULL CHECK (forecast_rows >= 0),
            history_files integer NOT NULL CHECK (history_files >= 0),
            history_rows bigint NOT NULL CHECK (history_rows >= 0),
            loaded_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, run_id),
            FOREIGN KEY (tenant_id, run_id) REFERENCES forecasting.runs (tenant_id, id)
        )
        """
    )
    for statement in tenant_isolation_statements("run_projections", schema="forecasting"):
        op.execute(statement)
    for role, privileges in GRANTS.items():
        op.execute(f"GRANT {privileges} ON forecasting.run_projections TO {role}")


def downgrade() -> None:
    op.execute("DROP TABLE forecasting.run_projections")
