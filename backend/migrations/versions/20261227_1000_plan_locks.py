"""planning: locks in the log of a plan version's edits (issue #506, 05-planning-engine §5.6).

A `lock` and its `unlock` are events of `planning.adjustments`, in the order of the edits. An unlock names its lock in
`undoes`, once. Neither has a rule or a value.

Revision ID: 2f8c6a1e9b35
Revises: b5e2c7a90d16
Create Date: 2026-12-27 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "2f8c6a1e9b35"
down_revision: str | Sequence[str] | None = "b5e2c7a90d16"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE planning.adjustments
            DROP CONSTRAINT adjustments_operation_check,
            ADD CONSTRAINT adjustments_operation_check
                CHECK (operation IN ('set_total', 'delta', 'scale', 'undo', 'lock', 'unlock')),
            DROP CONSTRAINT adjustments_undoes_check,
            ADD CONSTRAINT adjustments_undoes_check
                CHECK ((operation IN ('undo', 'unlock')) = (undoes IS NOT NULL)),
            ADD CONSTRAINT adjustments_lock_check CHECK (
                operation NOT IN ('lock', 'unlock')
                OR (value = 0 AND rule IS NULL AND coalesce(series, 0) = 0 AND coalesce(delta, 0) = 0)
            )
        """
    )
    # Every edit asks which locks are in force.
    op.execute(
        "CREATE INDEX ix_adjustments_locks ON planning.adjustments (tenant_id, plan_version_id, seq) "
        "WHERE operation = 'lock'"
    )
    op.execute(
        "CREATE UNIQUE INDEX adjustments_unlocked_once ON planning.adjustments (tenant_id, plan_version_id, undoes) "
        "WHERE operation = 'unlock'"
    )


def downgrade() -> None:
    """Refused by the older check while the log has a lock: without it, the edits after it would be others, and the log
    is never rewritten."""
    op.execute("DROP INDEX planning.adjustments_unlocked_once")
    op.execute("DROP INDEX planning.ix_adjustments_locks")
    op.execute(
        """
        ALTER TABLE planning.adjustments
            DROP CONSTRAINT adjustments_lock_check,
            DROP CONSTRAINT adjustments_undoes_check,
            ADD CONSTRAINT adjustments_undoes_check CHECK ((operation = 'undo') = (undoes IS NOT NULL)),
            DROP CONSTRAINT adjustments_operation_check,
            ADD CONSTRAINT adjustments_operation_check CHECK (operation IN ('set_total', 'delta', 'scale', 'undo'))
        """
    )
