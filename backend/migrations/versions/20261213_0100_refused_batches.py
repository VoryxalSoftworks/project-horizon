"""ingestion: a batch the catalog refuses after its checks ends `failed` and keeps its staged table (#250).

Until now only staging failed a batch, before anything was in `raw/`, so a `failed` batch had no `raw_prefix`
and no `rows`. A master data batch whose rows the catalog refuses fails after it was validated: it keeps both, so
the tenant sees how many rows the file had and the problem names them by row number.

Revision ID: 55a66d58f770
Revises: 2a7c5e9d1f48
Create Date: 2026-12-13 01:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "55a66d58f770"
down_revision: str | Sequence[str] | None = "2a7c5e9d1f48"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOADED = "'staged', 'validated', 'quarantined', 'committed'"


def upgrade() -> None:
    op.execute(
        f"""
        ALTER TABLE ingestion.batches
            DROP CONSTRAINT batches_raw_check,
            ADD CONSTRAINT batches_raw_check CHECK (
                CASE
                    WHEN status IN ({LOADED}) THEN raw_prefix IS NOT NULL AND rows IS NOT NULL
                    WHEN status = 'failed' THEN (raw_prefix IS NULL) = (rows IS NULL)
                    ELSE raw_prefix IS NULL AND rows IS NULL
                END
            )
        """
    )


def downgrade() -> None:
    """Fails, changing nothing, while a failed batch keeps its staged table: the old check cannot hold it."""
    op.execute(
        f"""
        ALTER TABLE ingestion.batches
            DROP CONSTRAINT batches_raw_check,
            ADD CONSTRAINT batches_raw_check CHECK (
                (status IN ({LOADED})) = (raw_prefix IS NOT NULL AND rows IS NOT NULL)
            )
        """
    )
