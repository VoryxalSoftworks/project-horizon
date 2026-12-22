"""platform: the run chain each tenant grant drives (#184).

- `platform.grant_runs`: one row per grant that has run an activity, with the first run id of the workflow
  chain it ran in. A grant drives only that chain (08 §4.1, horizon.core.workflows.runs). Written once by the
  worker; a row is useless once `expires_at` (the grant's expiry) has passed.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "8d1f4b6e2a73"
down_revision: str | Sequence[str] | None = "e8b3c5d1f720"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE platform.grant_runs (
            tenant_id uuid NOT NULL,
            grant_digest bytea NOT NULL CHECK (octet_length(grant_digest) = 32),
            first_run_id text NOT NULL CHECK (length(first_run_id) BETWEEN 1 AND 128),
            expires_at timestamptz NOT NULL,
            PRIMARY KEY (tenant_id, grant_digest)
        )
        """
    )
    for statement in tenant_isolation_statements("grant_runs", schema="platform"):
        op.execute(statement)
    op.execute("GRANT USAGE ON SCHEMA platform TO worker_rt")
    op.execute("GRANT SELECT, INSERT ON platform.grant_runs TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE platform.grant_runs")
    op.execute("REVOKE USAGE ON SCHEMA platform FROM worker_rt")
