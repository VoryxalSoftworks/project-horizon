"""forecasting: an export may be of a plan version (#314).

`forecasting.exports.kind` accepts `plan` next to `forecast` and `holdout`. Such an export names the plan version and
the last of its edits that the file has (`edits_seq`); `run_id` is the run that the plan is built on. It only adds: the
code before this revision never writes the new kind. A downgrade restores the old CHECK, and fails while a plan export
is recorded (an export expires in 7 days, and its row stays).

Revision ID: c7e1a4d92f56
Revises: 9b2d5f7a1c38
Create Date: 2026-12-25 14:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "c7e1a4d92f56"
down_revision: str | Sequence[str] | None = "9b2d5f7a1c38"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE forecasting.exports
            ADD COLUMN plan_version_id uuid,
            ADD COLUMN edits_seq integer CHECK (edits_seq >= 0),
            ADD CONSTRAINT exports_plan_version_fkey
                FOREIGN KEY (tenant_id, plan_version_id) REFERENCES planning.plan_versions (tenant_id, id),
            DROP CONSTRAINT exports_kind_check,
            ADD CONSTRAINT exports_kind_check CHECK (kind IN ('forecast', 'holdout', 'plan')),
            ADD CONSTRAINT exports_plan_check CHECK (
                (kind = 'plan') = (plan_version_id IS NOT NULL) AND (kind = 'plan') = (edits_seq IS NOT NULL)
            )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE forecasting.exports
            DROP CONSTRAINT exports_plan_check,
            DROP CONSTRAINT exports_kind_check,
            ADD CONSTRAINT exports_kind_check CHECK (kind IN ('forecast', 'holdout')),
            DROP COLUMN edits_seq,
            DROP COLUMN plan_version_id
        """
    )
