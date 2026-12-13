"""forecasting: exports of a completed forecast run, made in the background and downloaded by link (#151).

`forecasting.exports` holds one export: the run, the kind (the forecast with the history it used, or the holdout
report), the format, and its state. The API records the request (02-data-platform §7); the worker writes the file
into the tenant's `exports/` prefix and marks it ready, with its size, row count and SHA-256, or failed with a
code. A tenant table under forced RLS: the API inserts and reads, the worker reads and updates, nobody deletes. An
export expires 7 days after it was requested, when the lake's lifecycle deletes its file.

Revision ID: 4b8e2f6a9d17
Revises: 7d41b9e2c5a3
Create Date: 2026-12-13 05:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "4b8e2f6a9d17"
down_revision: str | Sequence[str] | None = "7d41b9e2c5a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {"api_rt": "SELECT, INSERT", "worker_rt": "SELECT, UPDATE"}


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE forecasting.exports (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            run_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('forecast', 'holdout')),
            format text NOT NULL CHECK (format IN ('csv', 'xlsx')),
            status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'ready', 'failed')),
            rows bigint CHECK (rows >= 0),
            bytes bigint CHECK (bytes >= 0),
            sha256 text CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            error_code text CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz CHECK (finished_at >= created_at),
            expires_at timestamptz NOT NULL CHECK (expires_at > created_at),
            PRIMARY KEY (tenant_id, id),
            FOREIGN KEY (tenant_id, run_id) REFERENCES forecasting.runs (tenant_id, id),
            CHECK ((status = 'ready') = (sha256 IS NOT NULL AND rows IS NOT NULL AND bytes IS NOT NULL)),
            CHECK ((status = 'failed') = (error_code IS NOT NULL)),
            CHECK ((status = 'queued') = (finished_at IS NULL))
        )
        """
    )
    # A request finds the run's export of the same kind and format that it can reuse.
    op.execute("CREATE INDEX exports_of_run ON forecasting.exports (tenant_id, run_id, kind, format, created_at)")
    for statement in tenant_isolation_statements("exports", schema="forecasting"):
        op.execute(statement)
    for role, privileges in GRANTS.items():
        op.execute(f"GRANT {privileges} ON forecasting.exports TO {role}")


def downgrade() -> None:
    op.execute("DROP TABLE forecasting.exports")
