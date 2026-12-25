"""planning: undoing an edit, and folding the edits of a plan version (issue #31, ADR-0025).

An undo is one more edit, `undo`, that names the `seq` of the edit it takes back. `planning.adjustment_folds`: up to
which edit the serving store also has the edits of a version added up, one row per series. The worker adds them.

Revision ID: 4e8a1c6d9f27
Revises: c7e1a4d92f56
Create Date: 2026-12-25 15:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "4e8a1c6d9f27"
down_revision: str | Sequence[str] | None = "c7e1a4d92f56"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ASKED = (
    "tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, first_period, last_period, demand_type, "
    "reason, created_by, created_at"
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
            ADD COLUMN undoes integer,
            DROP CONSTRAINT adjustments_operation_check,
            ADD CONSTRAINT adjustments_operation_check CHECK (operation IN ('set_total', 'delta', 'scale', 'undo')),
            ADD CONSTRAINT adjustments_undoes_check CHECK ((operation = 'undo') = (undoes IS NOT NULL)),
            ADD CONSTRAINT adjustments_undoes_earlier CHECK (undoes < seq),
            ADD CONSTRAINT adjustments_undoes_fkey FOREIGN KEY (tenant_id, plan_version_id, undoes)
                REFERENCES planning.adjustments (tenant_id, plan_version_id, seq)
        """
    )
    _keep_as_asked(f"{ASKED}, undoes")
    op.execute("GRANT INSERT (undoes) ON planning.adjustments TO api_rt")

    op.execute(
        """
        CREATE TABLE planning.adjustment_folds (
            tenant_id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            seq integer NOT NULL,
            series integer NOT NULL CHECK (series >= 0),
            folded_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, plan_version_id, seq),
            FOREIGN KEY (tenant_id, plan_version_id, seq)
                REFERENCES planning.adjustments (tenant_id, plan_version_id, seq)
        )
        """
    )
    for statement in tenant_isolation_statements("adjustment_folds", schema="planning"):
        op.execute(statement)
    op.execute("GRANT SELECT ON planning.adjustment_folds TO api_rt, worker_rt")
    op.execute("GRANT INSERT ON planning.adjustment_folds TO worker_rt")


def downgrade() -> None:
    """Refused by the older check while the log has an undo: the log is never rewritten."""
    op.execute("DROP TABLE planning.adjustment_folds")
    _keep_as_asked(ASKED)
    op.execute(
        """
        ALTER TABLE planning.adjustments
            DROP CONSTRAINT adjustments_undoes_fkey,
            DROP CONSTRAINT adjustments_undoes_earlier,
            DROP CONSTRAINT adjustments_undoes_check,
            DROP CONSTRAINT adjustments_operation_check,
            DROP COLUMN undoes,
            ADD CONSTRAINT adjustments_operation_check CHECK (operation IN ('set_total', 'delta', 'scale'))
        """
    )
