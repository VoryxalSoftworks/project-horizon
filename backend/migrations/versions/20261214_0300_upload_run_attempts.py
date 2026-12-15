"""ingestion: the attempt of each upload's inspect workflow and each batch's stage workflow (#189).

A workflow that ran out of retries left its upload or batch waiting for good: each workflow id runs once. Asking
again now starts the next attempt under its own id (`<upload_id>.r<n>`), and `run_attempt` is how two requests
agree on it: the API takes the next one with a compare-and-set, so only one of them resumes.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "6f3c1a9e4b28"
down_revision: str | Sequence[str] | None = "c3a9d5e7f214"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("uploads", "batches")


def upgrade() -> None:
    for table in TABLES:
        op.execute(
            f"ALTER TABLE ingestion.{table} ADD COLUMN run_attempt smallint NOT NULL DEFAULT 1"
            " CHECK (run_attempt BETWEEN 1 AND 100)"
        )
        op.execute(f"GRANT UPDATE (run_attempt) ON ingestion.{table} TO api_rt")


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"REVOKE UPDATE (run_attempt) ON ingestion.{table} FROM api_rt")
        op.execute(f"ALTER TABLE ingestion.{table} DROP COLUMN run_attempt")
