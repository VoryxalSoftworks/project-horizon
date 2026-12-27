"""billing: meter planner seats and storage (issue #319)

- `billing.usage_daily` and `billing.usage_warnings` take two more meters, `planner_seats` and `storage_bytes`.
- `billing.subscriptions.planner_seats_limit`: seats sold beyond the plan's; null for the plan's own.
- `worker_rt` may read `tenancy.members.roles`: the daily job counts the members who can edit a plan. It already reads
  the tenant and the state, under row-level security.

Revision ID: 5a8d2f6c9b14
Revises: 9d3b6c1e8f47
Create Date: 2026-12-26 21:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "5a8d2f6c9b14"
down_revision: str | Sequence[str] | None = "9d3b6c1e8f47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("usage_daily", "usage_warnings")
METERS = "'active_series', 'planner_seats', 'storage_bytes'"


def upgrade() -> None:
    for table in TABLES:
        op.execute(
            f"ALTER TABLE billing.{table} DROP CONSTRAINT {table}_meter_check, "
            f"ADD CONSTRAINT {table}_meter_check CHECK (meter IN ({METERS}))"
        )
    op.execute(
        "ALTER TABLE billing.subscriptions ADD COLUMN planner_seats_limit integer CHECK (planner_seats_limit > 0)"
    )
    op.execute("GRANT SELECT (roles) ON tenancy.members TO worker_rt")


def downgrade() -> None:
    op.execute("REVOKE SELECT (roles) ON tenancy.members FROM worker_rt")
    op.execute("ALTER TABLE billing.subscriptions DROP COLUMN planner_seats_limit")
    for table in TABLES:  # records cannot be deleted, so the ones already there stay and are not checked
        op.execute(
            f"ALTER TABLE billing.{table} DROP CONSTRAINT {table}_meter_check, "
            f"ADD CONSTRAINT {table}_meter_check CHECK (meter IN ('active_series')) NOT VALID"
        )
