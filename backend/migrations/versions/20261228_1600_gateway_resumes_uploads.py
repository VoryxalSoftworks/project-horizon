"""ingestion: the gateway resumes an upload or a batch whose workflow ended without a result (#529).

Taking the next attempt updates `run_attempt` (#189), and only the API's role could: an agent that asked again got a
500. The gateway's role gets that column of the two tables and no other. The forced row-level security policy of each
table covers updates, so it reaches only rows of the bound tenant.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "c3e8f1b6a274"
down_revision: str | Sequence[str] | None = "8d3f5b1c7e64"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("uploads", "batches")


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"GRANT UPDATE (run_attempt) ON ingestion.{table} TO ingest_rt")


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"REVOKE UPDATE (run_attempt) ON ingestion.{table} FROM ingest_rt")
