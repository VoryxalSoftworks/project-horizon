"""forecasting: each run's error and bias at its decision lag (#102).

- `forecasting.run_accuracy`: one row per completed run, written by the worker in the transaction that completes
  it: the holdout WAPE and bias of the chosen models over every series, at the run's decision lag, next to
  seasonal naive's. The API reads it for the forecast review screen instead of the lake.
- `runs_by_creation`: lists a tenant's runs newest first, one index range per page.
- `forecasting.runs.published_at`: when the run first became its scope's published run. `published_runs` holds
  only the current one, so a run that was published and then superseded keeps its time here. Filled for the
  current published runs from their pointer.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5d1b7e9c3a42"
down_revision: str | Sequence[str] | None = "c3a9d5e7f214"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {"api_rt": "SELECT", "worker_rt": "SELECT, INSERT"}


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE forecasting.run_accuracy (
            tenant_id uuid NOT NULL,
            run_id uuid NOT NULL,
            lag_first smallint NOT NULL CHECK (lag_first >= 1),
            lag_last smallint NOT NULL CHECK (lag_last >= lag_first),
            series integer NOT NULL CHECK (series >= 0),
            demand double precision NOT NULL,
            wape double precision,
            bias double precision,
            seasonal_naive_wape double precision,
            seasonal_naive_bias double precision,
            recorded_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, run_id),
            FOREIGN KEY (tenant_id, run_id) REFERENCES forecasting.runs (tenant_id, id)
        )
        """
    )
    for statement in tenant_isolation_statements("run_accuracy", schema="forecasting"):
        op.execute(statement)
    op.execute("ALTER TABLE forecasting.runs ADD COLUMN published_at timestamptz")
    op.execute(
        "UPDATE forecasting.runs r SET published_at = p.published_at FROM forecasting.published_runs p "
        "WHERE p.tenant_id = r.tenant_id AND p.run_id = r.id"
    )
    op.execute("CREATE INDEX runs_by_creation ON forecasting.runs (tenant_id, created_at DESC, id DESC)")
    for role, privileges in GRANTS.items():
        op.execute(f"GRANT {privileges} ON forecasting.run_accuracy TO {role}")


def downgrade() -> None:
    op.execute("DROP INDEX forecasting.runs_by_creation")
    op.execute("ALTER TABLE forecasting.runs DROP COLUMN published_at")
    op.execute("DROP TABLE forecasting.run_accuracy")
