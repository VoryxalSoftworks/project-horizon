"""planning: a plan version made from an earlier one, with its edits (issue #433, 05-planning-engine §5.4).

- `plan_versions.based_on`: the version it was made from. It never changes, as the rest of what a version was made from.
- `adjustments.carried_from`: the `seq` that an edit has in that version. No edit is carried twice into one version.

Revision ID: a4f8d2c6b173
Revises: b6e4d2a8f713
Create Date: 2026-12-25 23:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a4f8d2c6b173"
down_revision: str | Sequence[str] | None = "b6e4d2a8f713"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ASKED = (
    "tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, first_period, last_period, demand_type, "
    "reason, created_by, created_at, undoes"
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
        ALTER TABLE planning.plan_versions
            ADD COLUMN based_on uuid,
            ADD CONSTRAINT plan_versions_based_on_check CHECK (based_on <> id),
            ADD CONSTRAINT plan_versions_based_on_fkey FOREIGN KEY (tenant_id, based_on)
                REFERENCES planning.plan_versions (tenant_id, id)
        """
    )
    op.execute(
        """
        CREATE FUNCTION planning.check_plan_version_origin() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'what a plan version was made from never changes' USING ERRCODE = 'check_violation';
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER plan_versions_origin BEFORE UPDATE ON planning.plan_versions "
        "FOR EACH ROW WHEN (OLD.based_on IS DISTINCT FROM NEW.based_on) "
        "EXECUTE FUNCTION planning.check_plan_version_origin()"
    )
    op.execute("GRANT INSERT (based_on) ON planning.plan_versions TO api_rt")
    op.execute(
        """
        ALTER TABLE planning.adjustments
            ADD COLUMN carried_from integer,
            ADD CONSTRAINT adjustments_carried_from_check
                CHECK (carried_from IS NULL OR (carried_from >= 1 AND operation <> 'undo')),
            ADD CONSTRAINT adjustments_carried_once UNIQUE (tenant_id, plan_version_id, carried_from)
        """
    )
    _keep_as_asked(f"{ASKED}, carried_from")
    op.execute("GRANT INSERT (carried_from) ON planning.adjustments TO api_rt")


def downgrade() -> None:
    """The copies stay, as drafts with edits of their own."""
    _keep_as_asked(ASKED)
    op.execute("ALTER TABLE planning.adjustments DROP COLUMN carried_from")
    op.execute("DROP TRIGGER plan_versions_origin ON planning.plan_versions")
    op.execute("DROP FUNCTION planning.check_plan_version_origin()")
    op.execute("ALTER TABLE planning.plan_versions DROP COLUMN based_on")
