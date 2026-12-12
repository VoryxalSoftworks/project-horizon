"""ingestion: data quality reports and the batch states they decide (02-data-platform §2.2; issue #17).

- `batches.status` gains `validated` and `quarantined`. A `staged` batch is now still in progress, so its
  `finished_at` may be empty; batches staged before this migration keep theirs.
- `dq_reports`: one per batch, written once with the verdict.
- `dq_series`: the counts per series of a report, at most 50,000, ranked from the most missing periods.

Both are tenant tables: forced RLS, keys led by `tenant_id`, and foreign keys that include it. The worker
writes them and the API reads them; nobody updates them.

Revision ID: 8c1f4b7d2e60
Revises: 5d7e9a1c3b20
Create Date: 2026-12-12 04:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "8c1f4b7d2e60"
down_revision: str | Sequence[str] | None = "5d7e9a1c3b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("dq_reports", "dq_series")
GRANTS = {"api_rt": "SELECT", "worker_rt": "SELECT, INSERT"}


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE ingestion.batches
            DROP CONSTRAINT batches_status_check,
            DROP CONSTRAINT batches_check,
            DROP CONSTRAINT batches_check1,
            ADD CONSTRAINT batches_status_check
                CHECK (status IN ('staging', 'staged', 'validated', 'quarantined', 'failed')),
            ADD CONSTRAINT batches_raw_check CHECK (
                (status IN ('staged', 'validated', 'quarantined')) = (raw_prefix IS NOT NULL AND rows IS NOT NULL)
            ),
            ADD CONSTRAINT batches_finished_check CHECK (
                CASE status
                    WHEN 'staging' THEN finished_at IS NULL
                    WHEN 'staged' THEN true
                    ELSE finished_at IS NOT NULL
                END
            )
        """
    )
    op.execute(
        """
        CREATE TABLE ingestion.dq_reports (
            tenant_id uuid NOT NULL,
            batch_id uuid NOT NULL,
            grain jsonb CHECK (jsonb_typeof(grain) = 'object'),
            rows bigint NOT NULL CHECK (rows >= 0),
            findings jsonb NOT NULL CHECK (jsonb_typeof(findings) = 'array'),
            totals jsonb CHECK (jsonb_typeof(totals) = 'object'),
            series_listed integer NOT NULL CHECK (series_listed BETWEEN 0 AND 50000),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, batch_id),
            FOREIGN KEY (tenant_id, batch_id) REFERENCES ingestion.batches (tenant_id, id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ingestion.dq_series (
            tenant_id uuid NOT NULL,
            batch_id uuid NOT NULL,
            rank integer NOT NULL CHECK (rank >= 1),
            keys jsonb NOT NULL CHECK (jsonb_typeof(keys) = 'object'),
            first_period date NOT NULL,
            last_period date NOT NULL CHECK (last_period >= first_period),
            periods integer NOT NULL CHECK (periods >= 1),
            observed integer NOT NULL CHECK (observed >= 0),
            zeros integer NOT NULL CHECK (zeros BETWEEN 0 AND observed),
            censored integer NOT NULL CHECK (censored >= 0),
            missing integer NOT NULL CHECK (missing >= 0),
            longest_gap integer NOT NULL CHECK (longest_gap BETWEEN 0 AND missing),
            PRIMARY KEY (tenant_id, batch_id, rank),
            FOREIGN KEY (tenant_id, batch_id) REFERENCES ingestion.dq_reports (tenant_id, batch_id),
            CHECK (observed + censored + missing = periods)
        )
        """
    )
    for table in TABLES:
        for statement in tenant_isolation_statements(table, schema="ingestion"):
            op.execute(statement)
        for role, privileges in GRANTS.items():
            op.execute(f"GRANT {privileges} ON ingestion.{table} TO {role}")


def downgrade() -> None:
    """Fails, changing nothing, while a batch is validated or quarantined: the old states cannot say so."""
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE ingestion.{table}")
    op.execute(
        """
        ALTER TABLE ingestion.batches
            DROP CONSTRAINT batches_status_check,
            DROP CONSTRAINT batches_raw_check,
            DROP CONSTRAINT batches_finished_check,
            ADD CONSTRAINT batches_status_check CHECK (status IN ('staging', 'staged', 'failed')),
            ADD CONSTRAINT batches_check
                CHECK ((status = 'staged') = (raw_prefix IS NOT NULL AND rows IS NOT NULL)),
            ADD CONSTRAINT batches_check1 CHECK ((status = 'staging') = (finished_at IS NULL))
        """
    )
