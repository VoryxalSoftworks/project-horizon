"""identity, tenancy, notifications: when a company's directory last called, who it could not shut out, and a notice
before its key ends (issue #592).

- `identity.api_keys.last_used_at` is written for provisioning keys (`scim.provision`), at most once a minute.
  `reminded_days` has the days before the end that tenant admins were told of last. `api_rt` writes both.
- `scim_users_with_access` has only the people who are inactive or deleted at the directory and still have access, so
  that a page of them does not read the whole list.
- A notice can be of the end of that key (`scim_key_ending`): it names no run, plan or comment, and its scope is the
  last day, as that of `sso_ending`.
- Each tenant with a provisioning key gets its `scim-key-reminder` row of `core.due_work`, due now.

Revision ID: 6e3a9d5c1b84
Revises: c3f81d6a9e27
Create Date: 2026-12-30 01:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "6e3a9d5c1b84"
down_revision: str | Sequence[str] | None = "c3f81d6a9e27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Every kind of notice there is, as 3f7a9c1e5d24 left them, and the one of the directory's key.
KINDS = """
    (kind IN ('run_completed', 'run_failed') AND run_id IS NOT NULL AND num_nonnulls(plan_version_id, comment_id) = 0)
    OR (kind IN ('comment_mention', 'comment_reply') AND run_id IS NULL
        AND num_nonnulls(plan_version_id, comment_id) = 2)
    OR (kind IN ({alone}) AND num_nonnulls(run_id, plan_version_id, comment_id) = 0)
"""
ALONE = "'sso_ending', 'support_requested', 'support_opened'"
CHOSEN = "'run_completed', 'run_failed', 'comment_mention', 'comment_reply', 'sso_ending'"
NEW = "'scim_key_ending'"
OF_A_DAY = """
    CASE WHEN kind IN ({kinds}) THEN scope ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$'
         ELSE scope ~ '^[a-z][a-z0-9_-]{{0,63}}$' END
"""


def _check(table: str, name: str, check: str) -> None:
    op.execute(
        f"ALTER TABLE notifications.{table} DROP CONSTRAINT {table}_{name}_check, "
        f"ADD CONSTRAINT {table}_{name}_check CHECK ({check})"
    )


def _kinds(alone: str, chosen: str, of_a_day: str) -> None:
    _check("notices", "kind", KINDS.format(alone=alone))
    _check("notices", "scope", OF_A_DAY.format(kinds=of_a_day))
    _check("preferences", "kind", f"kind IN ({chosen})")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE identity.api_keys ADD COLUMN last_used_at timestamptz, "
        "ADD COLUMN reminded_days smallint CHECK (reminded_days IN (30, 7))"
    )
    op.execute("GRANT UPDATE (last_used_at, reminded_days) ON identity.api_keys TO api_rt")
    op.execute(
        "CREATE INDEX scim_users_with_access ON tenancy.scim_users (tenant_id, id) "
        "WHERE NOT active AND (due OR refused IS NOT NULL)"
    )
    _kinds(f"{ALONE}, {NEW}", f"{CHOSEN}, {NEW}", f"'sso_ending', {NEW}")
    op.execute("ALTER TABLE identity.api_keys NO FORCE ROW LEVEL SECURITY")  # the owner reads all, here only
    op.execute(
        "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) "
        "SELECT DISTINCT tenant_id, 'scim-key-reminder', 'keys', now() FROM identity.api_keys "
        "WHERE permissions = ARRAY['scim.provision'] AND revoked_at IS NULL AND expires_at > now() "
        "ON CONFLICT (tenant_id, kind, item_id) DO NOTHING"
    )
    op.execute("ALTER TABLE identity.api_keys FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("DELETE FROM core.due_work WHERE kind = 'scim-key-reminder'")
    for table in ("notices", "preferences"):
        op.execute(f"ALTER TABLE notifications.{table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"DELETE FROM notifications.{table} WHERE kind = {NEW}")  # noqa: S608 - constants
        op.execute(f"ALTER TABLE notifications.{table} FORCE ROW LEVEL SECURITY")
    _kinds(ALONE, CHOSEN, "'sso_ending'")
    op.execute("DROP INDEX tenancy.scim_users_with_access")
    op.execute("ALTER TABLE identity.api_keys DROP COLUMN reminded_days, DROP COLUMN last_used_at")
