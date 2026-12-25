"""Why a forecast run failed (issue #434, 04-forecasting-engine §12.1).

`forecasting.runs.error_code` holds a code of `RunFailure`, never a message. Only a failed run has one. It is null for
the runs that failed before, whose reason nobody kept, and for those a worker of the version before ends.

The downgrade drops the codes: those runs are then failed without a reason, as before.

Revision ID: b6e4d2a8f713
Revises: c7e1a4d92f56
Create Date: 2026-12-25 14:30:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b6e4d2a8f713"
down_revision: str | Sequence[str] | None = "c7e1a4d92f56"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE forecasting.runs
            ADD COLUMN error_code text CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$'),
            ADD CONSTRAINT runs_error_code_of_a_failed_run CHECK (error_code IS NULL OR status = 'failed')
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE forecasting.runs DROP COLUMN error_code")
