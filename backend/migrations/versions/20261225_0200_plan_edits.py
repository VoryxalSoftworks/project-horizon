"""planning: the edits of a plan version (issue #431, ADR-0009, ADR-0025).

`planning.adjustments`: every edit, append-only, in the order of its `seq`. The API adds them, to a draft only and with
the next `seq`; the worker that applies one records how it ended, once. Triggers refuse the rest, whoever asks.

Revision ID: 9b2d5f7a1c38
Revises: 3f9c1d7a5e28
Create Date: 2026-12-25 02:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9b2d5f7a1c38"
down_revision: str | Sequence[str] | None = "3f9c1d7a5e28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ASKED = (
    "tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, first_period, last_period, demand_type, "
    "reason, created_by"
)
ENDED = "status, series, delta, error_code, ended_at"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE planning.adjustments (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            seq integer NOT NULL CHECK (seq >= 1),
            base_seq integer NOT NULL CHECK (base_seq >= 0 AND base_seq < seq),
            operation text NOT NULL CHECK (operation IN ('set_total', 'delta', 'scale')),
            value double precision NOT NULL CHECK (value > '-Infinity' AND value < 'Infinity'),
            scope jsonb NOT NULL CHECK (jsonb_typeof(scope) = 'array'),
            first_period date NOT NULL,
            last_period date NOT NULL CHECK (last_period >= first_period),
            demand_type text CHECK (demand_type IN ('order', 'shipment', 'invoice', 'pos')),
            reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 500),
            created_by text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'applied', 'failed')),
            series integer CHECK (series >= 0),
            delta double precision,
            error_code text,
            ended_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, plan_version_id, seq),
            FOREIGN KEY (tenant_id, plan_version_id) REFERENCES planning.plan_versions (tenant_id, id),
            CHECK ((status = 'pending') = (ended_at IS NULL)),
            CHECK ((status = 'applied') = (num_nonnulls(series, delta) = 2)),
            CHECK (status = 'applied' OR num_nonnulls(series, delta) = 0),
            CHECK ((status = 'failed') = (error_code IS NOT NULL))
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_adjustments_pending ON planning.adjustments (tenant_id, plan_version_id, seq) "
        "WHERE status = 'pending'"
    )
    op.execute(
        """
        CREATE FUNCTION planning.check_adjustment_is_next() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            state text;
        BEGIN
            SELECT v.status INTO state FROM planning.plan_versions v
            WHERE v.tenant_id = NEW.tenant_id AND v.id = NEW.plan_version_id FOR UPDATE;
            IF state IS DISTINCT FROM 'draft' THEN
                RAISE EXCEPTION 'only a draft is edited' USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.seq <> 1 + (
                SELECT count(*) FROM planning.adjustments a WHERE a.tenant_id = NEW.tenant_id
                AND a.plan_version_id = NEW.plan_version_id AND a.id <> NEW.id
            ) THEN
                RAISE EXCEPTION 'the edits of a plan version have no gaps' USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END
        $$
        """
    )
    # After the row, so that row-level security refuses another tenant's first.
    op.execute(
        "CREATE TRIGGER adjustments_next AFTER INSERT ON planning.adjustments "
        "FOR EACH ROW EXECUTE FUNCTION planning.check_adjustment_is_next()"
    )
    asked = ASKED + ", created_at"
    op.execute(
        f"""
        CREATE FUNCTION planning.check_adjustment_ends_once() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status <> 'pending' OR ({", ".join(f"OLD.{name}" for name in asked.split(", "))})
               IS DISTINCT FROM ({", ".join(f"NEW.{name}" for name in asked.split(", "))}) THEN
                RAISE EXCEPTION 'an edit never changes, and ends once' USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER adjustments_end BEFORE UPDATE ON planning.adjustments "
        "FOR EACH ROW EXECUTE FUNCTION planning.check_adjustment_ends_once()"
    )
    for statement in tenant_isolation_statements("adjustments", schema="planning"):
        op.execute(statement)
    op.execute("GRANT SELECT ON planning.adjustments TO api_rt, worker_rt")
    op.execute(f"GRANT INSERT ({ASKED}) ON planning.adjustments TO api_rt")
    op.execute(f"GRANT UPDATE ({ENDED}) ON planning.adjustments TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE planning.adjustments")
    op.execute("DROP FUNCTION planning.check_adjustment_is_next()")
    op.execute("DROP FUNCTION planning.check_adjustment_ends_once()")
