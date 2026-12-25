"""where the forecast of a run loaded for the grid is (issue #476)

`planning.grid_loads.by_code`: whether ClickHouse has the run in `forecast_series_by_code`, or in `forecast_series` as
every run loaded before this.

Revision ID: 4c7e2a9d5b13
Revises: a4f8d2c6b173
Create Date: 2026-12-25 22:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4c7e2a9d5b13"
down_revision: str | Sequence[str] | None = "a4f8d2c6b173"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE planning.grid_loads ADD COLUMN by_code boolean NOT NULL DEFAULT false")
    op.execute("GRANT UPDATE (by_code) ON planning.grid_loads TO worker_rt")


def downgrade() -> None:
    # The version before reads neither these runs nor the edits made since: it would answer a grid without rows.
    op.execute("ALTER TABLE planning.grid_loads ADD CONSTRAINT grid_loads_downgrade_check CHECK (NOT by_code)")
    op.execute("ALTER TABLE planning.grid_loads DROP CONSTRAINT grid_loads_downgrade_check")
    op.execute("REVOKE UPDATE (by_code) ON planning.grid_loads FROM worker_rt")
    op.execute("ALTER TABLE planning.grid_loads DROP COLUMN by_code")
