"""notifications: a notice that a scheduled forecast did not start (issue #637).

A notice can be of a schedule whose start was given up (`schedule_missed`): it names no run, plan or comment, and its
scope is the schedule's. Users choose where they want it, as for the end of a run.

Revision ID: 8c5f1b7e3d92
Revises: 4b9e2d7f6a35
Create Date: 2026-12-31 22:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "8c5f1b7e3d92"
down_revision: str | Sequence[str] | None = "4b9e2d7f6a35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Every kind of notice there is, as 6e3a9d5c1b84 left them, and the one of a schedule.
KINDS = """
    (num_nonnulls(sop_cycle_id, sop_stage, sop_task_id, calculation_id) = 0 AND (
        (kind IN ('run_completed', 'run_failed') AND run_id IS NOT NULL
            AND num_nonnulls(plan_version_id, comment_id) = 0)
        OR (kind IN ('comment_mention', 'comment_reply') AND run_id IS NULL
            AND num_nonnulls(plan_version_id, comment_id) = 2)
        OR (kind IN ({alone}) AND num_nonnulls(run_id, plan_version_id, comment_id) = 0)))
    OR (kind = 'urgent_purchases' AND calculation_id IS NOT NULL
        AND num_nonnulls(run_id, plan_version_id, comment_id, sop_cycle_id, sop_stage, sop_task_id) = 0)
    OR (kind IN ('deadline_soon', 'deadline_passed') AND num_nonnulls(run_id, comment_id, calculation_id) = 0
        AND num_nonnulls(plan_version_id, sop_cycle_id) >= 1 AND (sop_cycle_id IS NULL) = (sop_stage IS NULL)
        AND (sop_task_id IS NULL OR sop_cycle_id IS NOT NULL))
"""
ALONE = "'sso_ending', 'support_requested', 'support_opened', 'scim_key_ending'"
CHOSEN = (  # the others: always told
    "'run_completed', 'run_failed', 'comment_mention', 'comment_reply', 'sso_ending', 'urgent_purchases', "
    "'deadline_soon', 'deadline_passed', 'scim_key_ending'"
)
NEW = "'schedule_missed'"


def _check(table: str, name: str, check: str) -> None:
    op.execute(
        f"ALTER TABLE notifications.{table} DROP CONSTRAINT {table}_{name}_check, "
        f"ADD CONSTRAINT {table}_{name}_check CHECK ({check})"
    )


def _kinds(alone: str, chosen: str) -> None:
    _check("notices", "kind", KINDS.format(alone=alone))
    _check("preferences", "kind", f"kind IN ({chosen})")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    _kinds(f"{ALONE}, {NEW}", f"{CHOSEN}, {NEW}")


def downgrade() -> None:
    for table in ("notices", "preferences"):  # of every tenant: the owner is under row-level security too
        op.execute(f"ALTER TABLE notifications.{table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"DELETE FROM notifications.{table} WHERE kind = {NEW}")  # noqa: S608 - constants
        op.execute(f"ALTER TABLE notifications.{table} FORCE ROW LEVEL SECURITY")
    _kinds(ALONE, CHOSEN)
