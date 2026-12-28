"""inventory: purchase suggestions, their approval and their release to the ERP (issue #46).

- `inventory.replenishment_calculations`: one calculation of what to buy, from a published plan and the newest stock
  balances. One runs at a time per tenant (a partial unique index). The API adds it, and the worker ends it.
- `inventory.recommendations`: a purchase it proposes. The worker adds them, and deletes only those still proposed (a
  restrictive policy). The API records decisions. One that was exported never changes again (a trigger), so it is in one
  release for good.
- `inventory.purchase_releases`: a fixed list of accepted suggestions, for the customer's ERP. Rows are only inserted.
- `forecasting.exports` may be of a release, which has no run: `run_id` is then null.
- `catalog.item_locations` gets the minimum order quantity and the lot multiple of the dataset. Both are optional.

It only adds, and the code before this revision writes none of it. A downgrade fails while the export of a release is
recorded.

Revision ID: 4e9a7c2d5b81
Revises: 6f2b9d4e8a13
Create Date: 2026-12-28 22:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "4e9a7c2d5b81"
down_revision: str | Sequence[str] | None = "6f2b9d4e8a13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CALCULATIONS = """
CREATE TABLE inventory.replenishment_calculations (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    plan_version_id uuid NOT NULL,      -- no reference: a calculation stays when retention deletes its plan
    run_id uuid NOT NULL,
    edits_seq integer NOT NULL CHECK (edits_seq >= 0),
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'failed')),
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    created_by text NOT NULL,
    attempt uuid,                       -- the worker's attempt that may write: a new one takes over from a lost one
    finished_at timestamptz,
    order_date date,
    balance_snapshot_id uuid,           -- nor here: a suggestion has the numbers that it came from
    balance_day date,
    proposed integer CHECK (proposed >= 0),
    skipped jsonb,
    PRIMARY KEY (tenant_id, id),
    CHECK ((status = 'running') = (finished_at IS NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    CHECK ((status = 'completed') = (num_nulls(order_date, balance_snapshot_id, balance_day, proposed, skipped) = 0))
)
"""
RELEASES = """
CREATE TABLE inventory.purchase_releases (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    created_by text NOT NULL,
    lines integer NOT NULL CHECK (lines > 0),
    PRIMARY KEY (tenant_id, id)
)
"""
RECOMMENDATIONS = """
CREATE TABLE inventory.recommendations (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    calculation_id uuid NOT NULL,
    state text NOT NULL DEFAULT 'proposed' CHECK (state IN ('proposed', 'accepted', 'rejected', 'exported')),
    revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
    urgency integer NOT NULL,           -- the order of a list: below the reorder point, then by the days left
    item_code text COLLATE "C" NOT NULL,
    location_code text COLLATE "C" NOT NULL,
    order_date date NOT NULL,
    lead_time_days double precision NOT NULL CHECK (lead_time_days >= 0),
    review_days double precision NOT NULL CHECK (review_days >= 0),
    expected_receipt date NOT NULL,
    quantity double precision NOT NULL CHECK (quantity > 0),
    suggested_quantity double precision NOT NULL CHECK (suggested_quantity > 0),
    need double precision NOT NULL,
    minimum_order_quantity double precision,
    lot_multiple double precision,
    position double precision NOT NULL,
    reorder_point double precision NOT NULL,
    order_up_to double precision NOT NULL,
    below_reorder_point boolean NOT NULL,
    stockout_on date,
    reason text,
    decided_at timestamptz,
    decided_by text,
    release_id uuid,
    released_on date,
    counts_until date,                  -- of an exported one: no calculation asks for it after this day
    reopened_at timestamptz,            -- when an acceptance was last taken back
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, calculation_id) REFERENCES inventory.replenishment_calculations (tenant_id, id),
    FOREIGN KEY (tenant_id, release_id) REFERENCES inventory.purchase_releases (tenant_id, id),
    CHECK ((state = 'rejected') = (reason IS NOT NULL)),
    CHECK ((state = 'exported') = (release_id IS NOT NULL) AND (state = 'exported') = (released_on IS NOT NULL)
        AND (state = 'exported') = (counts_until IS NOT NULL)),
    CHECK (state = 'proposed' OR (decided_at IS NOT NULL AND decided_by IS NOT NULL))
)
"""
INDEXES = (
    "CREATE UNIQUE INDEX one_calculation_at_a_time ON inventory.replenishment_calculations (tenant_id) "
    "WHERE status = 'running'",
    "CREATE INDEX calculations_by_time ON inventory.replenishment_calculations (tenant_id, created_at DESC, id DESC)",
    "CREATE INDEX releases_by_time ON inventory.purchase_releases (tenant_id, created_at DESC, id DESC)",
    # Lists: the proposals of a calculation, and those of the other states, whatever the calculation.
    "CREATE INDEX recommendations_proposed ON inventory.recommendations "
    "(tenant_id, calculation_id, urgency, item_code, location_code, id) WHERE state = 'proposed'",
    "CREATE INDEX recommendations_decided ON inventory.recommendations "
    "(tenant_id, state, urgency, item_code, location_code, id) WHERE state <> 'proposed'",
    # One proposal of an item-location in a calculation, whatever its workers do.
    "CREATE UNIQUE INDEX recommendations_once ON inventory.recommendations "
    "(tenant_id, calculation_id, item_code, location_code)",
    # What is ordered and may not be in the balances yet, what was decided meanwhile, and the lines of a release.
    "CREATE INDEX recommendations_ordered ON inventory.recommendations (tenant_id, counts_until) "
    "WHERE state = 'exported'",
    "CREATE INDEX recommendations_accepted_at ON inventory.recommendations (tenant_id, decided_at) "
    "WHERE state IN ('accepted', 'exported')",
    "CREATE INDEX recommendations_reopened_at ON inventory.recommendations (tenant_id, reopened_at) "
    "WHERE reopened_at IS NOT NULL",
    "CREATE INDEX recommendations_released ON inventory.recommendations "
    "(tenant_id, release_id, item_code, location_code, id) WHERE release_id IS NOT NULL",
)
FINAL = """
CREATE FUNCTION inventory.check_recommendation_move() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.state = 'exported' THEN
        RAISE EXCEPTION 'an exported suggestion never changes' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.state = 'exported' AND OLD.state <> 'accepted' THEN
        RAISE EXCEPTION 'only an accepted suggestion is exported' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.revision <> OLD.revision + 1 THEN
        RAISE EXCEPTION 'each change of a suggestion is a revision' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$
"""
# Who made it and when, for a data subject request (ADR-0027).
SUBJECTS = {
    "replenishment_calculations": "tenant_id, id, created_by, created_at",
    "recommendations": "tenant_id, id, decided_by, decided_at",
    "purchase_releases": "tenant_id, id, created_by, created_at",
}
DECISION = (
    "state, revision, quantity, reason, decided_at, decided_by, release_id, released_on, counts_until, reopened_at"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE catalog.item_locations "
        "ADD COLUMN minimum_order_quantity double precision CHECK (minimum_order_quantity >= 0), "
        "ADD COLUMN lot_multiple double precision CHECK (lot_multiple > 0)"
    )
    for table in (CALCULATIONS, RELEASES, RECOMMENDATIONS):
        op.execute(table)
    for index in INDEXES:
        op.execute(index)
    for name in ("replenishment_calculations", "purchase_releases", "recommendations"):
        for statement in tenant_isolation_statements(name, schema="inventory"):
            op.execute(statement)
    op.execute(FINAL)
    op.execute("REVOKE ALL ON FUNCTION inventory.check_recommendation_move() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER recommendations_move BEFORE UPDATE ON inventory.recommendations "
        "FOR EACH ROW EXECUTE FUNCTION inventory.check_recommendation_move()"
    )
    op.execute("GRANT SELECT ON inventory.replenishment_calculations TO api_rt, worker_rt")
    op.execute(
        "GRANT INSERT (tenant_id, id, plan_version_id, run_id, edits_seq, created_by) "
        "ON inventory.replenishment_calculations TO api_rt"
    )
    op.execute(
        "GRANT UPDATE (status, attempt, error_code, finished_at, order_date, balance_snapshot_id, balance_day, "
        "proposed, skipped) ON inventory.replenishment_calculations TO worker_rt"
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON inventory.recommendations TO worker_rt")
    op.execute(
        "CREATE POLICY recommendations_worker_deletes ON inventory.recommendations AS RESTRICTIVE FOR DELETE "
        "TO worker_rt USING (state = 'proposed')"
    )
    op.execute("GRANT SELECT ON inventory.recommendations TO api_rt")
    op.execute(f"GRANT UPDATE ({DECISION}) ON inventory.recommendations TO api_rt")
    op.execute("GRANT SELECT ON inventory.purchase_releases TO api_rt, worker_rt")
    op.execute("GRANT INSERT (tenant_id, id, created_by, lines) ON inventory.purchase_releases TO api_rt")
    op.execute("GRANT USAGE ON SCHEMA inventory TO subject_rt")
    for table, names in SUBJECTS.items():
        op.execute(f"GRANT SELECT ({names}) ON inventory.{table} TO subject_rt")
    op.execute(
        """
        ALTER TABLE forecasting.exports
            ALTER COLUMN run_id DROP NOT NULL,
            ADD COLUMN release_id uuid,
            ADD CONSTRAINT exports_release_fkey
                FOREIGN KEY (tenant_id, release_id) REFERENCES inventory.purchase_releases (tenant_id, id),
            DROP CONSTRAINT exports_kind_check,
            ADD CONSTRAINT exports_kind_check CHECK (kind IN ('forecast', 'holdout', 'plan', 'release')),
            ADD CONSTRAINT exports_release_check CHECK (
                (kind = 'release') = (release_id IS NOT NULL) AND (kind = 'release') = (run_id IS NULL)
            )
        """
    )
    op.execute(
        "CREATE INDEX exports_of_release ON forecasting.exports (tenant_id, release_id, format, created_at) "
        "WHERE release_id IS NOT NULL"
    )


def downgrade() -> None:
    """The suggestions, their decisions and the releases go."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        ALTER TABLE forecasting.exports
            DROP CONSTRAINT exports_release_check,
            DROP CONSTRAINT exports_kind_check,
            ADD CONSTRAINT exports_kind_check CHECK (kind IN ('forecast', 'holdout', 'plan')),
            DROP COLUMN release_id,
            ALTER COLUMN run_id SET NOT NULL
        """
    )
    for name in ("recommendations", "purchase_releases", "replenishment_calculations"):
        op.execute(f"DROP TABLE inventory.{name}")
    op.execute("REVOKE USAGE ON SCHEMA inventory FROM subject_rt")
    op.execute("DROP FUNCTION inventory.check_recommendation_move()")
    op.execute("ALTER TABLE catalog.item_locations DROP COLUMN lot_multiple, DROP COLUMN minimum_order_quantity")
