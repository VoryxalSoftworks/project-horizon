"""planning: how an edit is shared between series (issue #107, 05-planning-engine §5.1).

- `adjustments.rule` and `reference_periods`: what its author asked. They never change. An edit from before has no rule.
- `adjustments.basis` and `shares`: what was worked out, kept before the edit's first row is written, so that
  another attempt and a replay take the same numbers.
- `grid_loads.history`: how many of the run's series have their last year in ClickHouse's `history_series_by_code`.

Revision ID: 7c3e9a1d5f84
Revises: e2b7f4a91c60
Create Date: 2026-12-26 07:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "7c3e9a1d5f84"
down_revision: str | Sequence[str] | None = "e2b7f4a91c60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ASKED = (
    "tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, first_period, last_period, demand_type, "
    "reason, created_by, created_at, undoes, carried_from"
)


def _keep_as_asked(columns: str) -> None:
    """The trigger function of migration 9b2d5f7a1c38, for these columns."""
    names = columns.split(", ")
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION planning.check_adjustment_ends_once() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status <> 'pending' OR ({", ".join(f"OLD.{name}" for name in names)})
               IS DISTINCT FROM ({", ".join(f"NEW.{name}" for name in names)}) THEN
                RAISE EXCEPTION 'an edit never changes, and ends once' USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE planning.adjustments
            ADD COLUMN rule text,
            ADD COLUMN reference_periods integer,
            ADD COLUMN basis text,
            ADD COLUMN shares double precision[],
            ADD CONSTRAINT adjustments_rule_check CHECK (rule IN ('proportional', 'equal', 'reference')),
            ADD CONSTRAINT adjustments_rule_fits CHECK (
                rule IS NULL OR rule = 'proportional'
                OR (operation IN ('set_total', 'delta') AND value >= 0)
            ),
            ADD CONSTRAINT adjustments_undo_has_no_rule CHECK (operation <> 'undo' OR rule IS NULL),
            ADD CONSTRAINT adjustments_reference_check CHECK (
                (rule IS NOT DISTINCT FROM 'reference') = (reference_periods IS NOT NULL)
                AND reference_periods BETWEEN 1 AND 365
            ),
            ADD CONSTRAINT adjustments_basis_check
                CHECK (basis IN ('consensus', 'statistical', 'history', 'equal')),
            ADD CONSTRAINT adjustments_shares_check CHECK (
                num_nonnulls(basis, shares) <> 1
                AND (rule IS NOT NULL OR basis IS NULL)
                AND (rule IS NULL OR status <> 'applied' OR basis IS NOT NULL)
                AND (status <> 'failed' OR basis IS NULL)
            )
        """
    )
    _keep_as_asked(f"{ASKED}, rule, reference_periods")
    op.execute("GRANT INSERT (rule, reference_periods) ON planning.adjustments TO api_rt")
    op.execute("GRANT UPDATE (basis, shares) ON planning.adjustments TO worker_rt")
    op.execute(
        "ALTER TABLE planning.grid_loads ADD COLUMN history bigint, "
        "ADD CONSTRAINT grid_loads_history_check CHECK (history IS NULL OR (kind = 'run' AND history >= 0))"
    )
    op.execute("GRANT UPDATE (history) ON planning.grid_loads TO worker_rt")


def downgrade() -> None:
    """Refused while the log has an edit with a rule: without it, the edit would be another one, and the log is never
    rewritten."""
    op.execute("ALTER TABLE planning.adjustments ADD CONSTRAINT adjustments_downgrade_check CHECK (rule IS NULL)")
    op.execute("ALTER TABLE planning.adjustments DROP CONSTRAINT adjustments_downgrade_check")
    op.execute("REVOKE UPDATE (history) ON planning.grid_loads FROM worker_rt")
    op.execute("ALTER TABLE planning.grid_loads DROP COLUMN history")
    _keep_as_asked(ASKED)
    op.execute(
        "ALTER TABLE planning.adjustments DROP COLUMN rule, DROP COLUMN reference_periods, DROP COLUMN basis, "
        "DROP COLUMN shares"
    )
