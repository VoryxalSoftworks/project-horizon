"""forecasting: the data scope that an export was made under (issue #562).

A limited member's export of a plan has only what is inside their scope. Its row keeps the id of the scope, so that the
file is theirs while they have that scope, and the scope's nodes, so that the worker needs no access to
`tenancy.data_scopes`.

Revision ID: 3e8b1c6f4a27
Revises: 9a4d7e2b6c13
Create Date: 2026-12-29 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "3e8b1c6f4a27"
down_revision: str | Sequence[str] | None = "9a4d7e2b6c13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE forecasting.exports
            ADD COLUMN data_scope_id uuid,
            ADD COLUMN data_scope_limits jsonb,
            ADD CONSTRAINT exports_data_scope_check CHECK (
                (data_scope_id IS NULL) = (data_scope_limits IS NULL) AND (data_scope_id IS NULL OR kind = 'plan')
            )
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE forecasting.exports
            DROP CONSTRAINT exports_data_scope_check,
            DROP COLUMN data_scope_limits,
            DROP COLUMN data_scope_id
        """
    )
