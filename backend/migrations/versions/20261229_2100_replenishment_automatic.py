"""inventory, notifications: purchase calculations that start by themselves (issue #553).

- `inventory.replenishment_automation`: a row per tenant, once an event, a decision or the setting needs one. It says
  whether calculations start by themselves (they do without a row), when the events came that want one, the newest
  balances told of, and when somebody last decided. The outbox's worker writes the events, the API the setting and the
  decisions, and the scheduler, as `api_rt`, takes the events back when it starts a calculation.
- Its trigger makes the tenant's `replenishment-start` row of `core.due_work` due, so no writer needs a grant on that
  table. An event that comes while the scheduler looks moves the due time, so its row stays.
- A notice can be of a purchase calculation (`urgent_purchases`).

It only adds.

Revision ID: 7d2b5e9c4a16
Revises: 3f7a9c1e5d24
Create Date: 2026-12-29 21:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "7d2b5e9c4a16"
down_revision: str | Sequence[str] | None = "3f7a9c1e5d24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = """
CREATE TABLE inventory.replenishment_automation (
    tenant_id uuid PRIMARY KEY,
    automatic boolean NOT NULL DEFAULT true,
    first_event_at timestamptz,         -- of the events that no calculation was started for
    last_event_at timestamptz,
    due_at timestamptz,                 -- when the scheduler looks at them
    balance_snapshot_id uuid,           -- no reference: retention deletes snapshots
    balance_day date,
    decided_at timestamptz,
    CONSTRAINT automation_events CHECK (
        num_nonnulls(first_event_at, last_event_at, due_at) IN (0, 3) AND last_event_at >= first_event_at
    ),
    CONSTRAINT automation_off_wants_nothing CHECK (automatic OR first_event_at IS NULL),
    CONSTRAINT automation_balances CHECK ((balance_snapshot_id IS NULL) = (balance_day IS NULL))
)
"""
DUE = """
CREATE FUNCTION inventory.replenishment_due() RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
    VALUES (NEW.tenant_id, 'replenishment-start', 'purchases', NEW.due_at)
    ON CONFLICT (tenant_id, kind, item_id)
    DO UPDATE SET due_at = EXCLUDED.due_at, leased_until = NULL;
    RETURN NULL;
END
$$
"""
EVENTS = "first_event_at, last_event_at, due_at"
GRANTS = (
    "SELECT ON inventory.replenishment_automation TO api_rt, worker_rt",
    f"INSERT (tenant_id, automatic, {EVENTS}, decided_at), UPDATE (automatic, {EVENTS}, decided_at) "
    "ON inventory.replenishment_automation TO api_rt",
    f"INSERT (tenant_id, {EVENTS}, balance_snapshot_id, balance_day), "
    f"UPDATE ({EVENTS}, balance_snapshot_id, balance_day) ON inventory.replenishment_automation TO worker_rt",
)

# Every kind of notice there is, as 3f7a9c1e5d24 left them, and the one of purchases.
BEFORE = """
    (kind IN ('run_completed', 'run_failed') AND run_id IS NOT NULL AND num_nonnulls(plan_version_id, comment_id) = 0)
    OR (kind IN ('comment_mention', 'comment_reply') AND run_id IS NULL
        AND num_nonnulls(plan_version_id, comment_id) = 2)
    OR (kind IN ('sso_ending', 'support_requested', 'support_opened')
        AND num_nonnulls(run_id, plan_version_id, comment_id) = 0)
"""
AFTER = f"""
    (calculation_id IS NULL AND ({BEFORE}))
    OR (kind = 'urgent_purchases' AND calculation_id IS NOT NULL
        AND num_nonnulls(run_id, plan_version_id, comment_id) = 0)
"""
CHOSEN = "'run_completed', 'run_failed', 'comment_mention', 'comment_reply', 'sso_ending'"  # the others: always told


def _kinds(notices: str, preferences: str) -> None:
    for table, check in (("notices", notices), ("preferences", preferences)):
        op.execute(
            f"ALTER TABLE notifications.{table} DROP CONSTRAINT {table}_kind_check, "
            f"ADD CONSTRAINT {table}_kind_check CHECK ({check})"
        )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(TABLE)
    for statement in tenant_isolation_statements("replenishment_automation", schema="inventory"):
        op.execute(statement)
    op.execute(DUE)
    op.execute("REVOKE ALL ON FUNCTION inventory.replenishment_due() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER replenishment_due AFTER INSERT OR UPDATE OF due_at ON inventory.replenishment_automation "
        "FOR EACH ROW WHEN (NEW.due_at IS NOT NULL) EXECUTE FUNCTION inventory.replenishment_due()"
    )
    for grant in GRANTS:
        op.execute(f"GRANT {grant}")
    op.execute("ALTER TABLE notifications.notices ADD COLUMN calculation_id uuid")
    _kinds(AFTER, f"kind IN ({CHOSEN}, 'urgent_purchases')")


def downgrade() -> None:
    """Calculations start only when somebody asks. The notices of purchases go."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in ("notices", "preferences"):  # of every tenant: the owner is under row-level security too
        op.execute(f"ALTER TABLE notifications.{table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"DELETE FROM notifications.{table} WHERE kind = 'urgent_purchases'")  # noqa: S608 - constants
        op.execute(f"ALTER TABLE notifications.{table} FORCE ROW LEVEL SECURITY")
    _kinds(BEFORE, f"kind IN ({CHOSEN})")
    op.execute("ALTER TABLE notifications.notices DROP COLUMN calculation_id")
    op.execute("DROP TABLE inventory.replenishment_automation")
    op.execute("DROP FUNCTION inventory.replenishment_due()")
    op.execute("DELETE FROM core.due_work WHERE kind = 'replenishment-start'")
