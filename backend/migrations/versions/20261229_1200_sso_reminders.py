"""tenancy, notifications: reminders before a certificate or client secret of customer SSO ends, and which members came
through the tenant's provider (issue #546).

- `tenancy.sso_connections.reminded` has the ends that tenant admins were told of: a last day and the days before it.
  The scheduler (`api_rt`) reads it and writes it with the event.
- `tenancy.members.federated` says who came through the provider. The daily comparison of members writes it.
- A notice can be of the company's sign-in (`sso_ending`): it names no run, plan or comment, and
  its scope is the last day.
- Each connection that exists gets its `sso-reminder` row of `core.due_work`, due now.

Revision ID: 5c1d8f3a9e60
Revises: 4e9a7c2d5b81
Create Date: 2026-12-29 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "5c1d8f3a9e60"
down_revision: str | Sequence[str] | None = "4e9a7c2d5b81"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RUN_KINDS = "'run_completed', 'run_failed'"
COMMENT_KINDS = "'comment_mention', 'comment_reply'"
RUN_OR_COMMENT = f"""
    (kind IN ({RUN_KINDS}) AND run_id IS NOT NULL AND num_nonnulls(plan_version_id, comment_id) = 0)
    OR (kind IN ({COMMENT_KINDS}) AND run_id IS NULL AND num_nonnulls(plan_version_id, comment_id) = 2)
"""

SCOPE = "scope ~ '^[a-z][a-z0-9_-]{0,63}$'"


def _scope(check: str) -> None:
    op.execute(
        "ALTER TABLE notifications.notices DROP CONSTRAINT notices_scope_check, "
        f"ADD CONSTRAINT notices_scope_check CHECK ({check})"
    )


def _kinds(notices: str, preferences: str) -> None:
    for table, check in (("notices", notices), ("preferences", preferences)):
        op.execute(
            f"ALTER TABLE notifications.{table} DROP CONSTRAINT {table}_kind_check, "
            f"ADD CONSTRAINT {table}_kind_check CHECK ({check})"
        )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE tenancy.sso_connections ADD COLUMN reminded text[] NOT NULL DEFAULT '{}' "
        "CHECK (cardinality(reminded) <= 6)"
    )
    op.execute("GRANT SELECT (reminded), UPDATE (reminded) ON tenancy.sso_connections TO api_rt")
    op.execute("ALTER TABLE tenancy.members ADD COLUMN federated boolean NOT NULL DEFAULT false")
    _kinds(
        f"{RUN_OR_COMMENT} OR (kind = 'sso_ending' AND num_nonnulls(run_id, plan_version_id, comment_id) = 0)",
        f"kind IN ({RUN_KINDS}, {COMMENT_KINDS}, 'sso_ending')",
    )
    _scope(f"CASE WHEN kind = 'sso_ending' THEN scope ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$' ELSE {SCOPE} END")
    op.execute("ALTER TABLE tenancy.sso_connections NO FORCE ROW LEVEL SECURITY")  # the owner reads all, here only
    op.execute(
        "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) "
        "SELECT tenant_id, 'sso-reminder', 'sso', now() FROM tenancy.sso_connections "
        "ON CONFLICT (tenant_id, kind, item_id) DO NOTHING"
    )
    op.execute("ALTER TABLE tenancy.sso_connections FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("DELETE FROM core.due_work WHERE kind = 'sso-reminder'")
    for table in ("notices", "preferences"):
        op.execute(f"ALTER TABLE notifications.{table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"DELETE FROM notifications.{table} WHERE kind = 'sso_ending'")  # noqa: S608 - constants
        op.execute(f"ALTER TABLE notifications.{table} FORCE ROW LEVEL SECURITY")
    _scope(SCOPE)
    _kinds(RUN_OR_COMMENT, f"kind IN ({RUN_KINDS}, {COMMENT_KINDS})")
    op.execute("ALTER TABLE tenancy.members DROP COLUMN federated")
    op.execute("ALTER TABLE tenancy.sso_connections DROP COLUMN reminded")
