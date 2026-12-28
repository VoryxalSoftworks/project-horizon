"""planning: a published plan freezes by itself, and what its edits did to its accuracy (issue #32, 05-planning-engine
§2 and §6).

- `planning.plan_versions.freezes_at`: when a published version is due to freeze, 03:00 UTC on the first day of its
  first period, which is midnight in São Paulo. The lifecycle trigger writes it at the publication and refuses any other
  value, so no caller chooses it. It also writes the due rows of the freeze and of the tenant's daily comparison, so
  a version that the release before publishes while this one is rolled out has them too.
- `planning.freeze_due_plan(version, by)`: freezes a published version that is due, on the database's clock, and says
  whether it did. `SECURITY DEFINER`, and only `worker_rt` may execute it: the worker still updates no plan version. It
  refuses to run without a bound tenant, names it, and refuses an owner that row-level security would not bind.
- `planning.plan_accuracy`: which version of the demand history a frozen plan was last compared with.
- `planning.fva_results`: the errors by level, and what each adjuster took from them, by period. Its rows are written
  again whole with each comparison. Both go with their plan version.
- The versions that are published now get their time, and a due row for the scheduler. So does the daily comparison of
  each tenant that has a published or a frozen version; later ones get it with their next publication.

Revision ID: 6f2b9d4e8a13
Revises: 3d8b1f6c9a47
Create Date: 2026-12-28 20:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "6f2b9d4e8a13"
down_revision: str | Sequence[str] | None = "3d8b1f6c9a47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
FIXED = "tenant_id, id, scope, version, name, run_id, created_by, created_at"


def freezes_at(version: str) -> str:
    """The first period of a run that is not loaded for the grid yet is the one that its as-of date is in."""
    return f"""((coalesce(
        (SELECT l.first_period FROM planning.grid_loads l
         WHERE l.tenant_id = {version}.tenant_id AND l.kind = 'run' AND l.target_id = {version}.run_id),
        (SELECT date_trunc(s.grain ->> 'bucket', r.as_of::timestamp)::date FROM forecasting.runs r
         JOIN ingestion.demand_snapshots s ON s.tenant_id = r.tenant_id AND s.id = r.snapshot_id
         WHERE r.tenant_id = {version}.tenant_id AND r.id = {version}.run_id)
    ) + time '03:00') AT TIME ZONE 'UTC')"""  # noqa: S608 - fixed pieces


def move(freezes: str) -> str:
    """The function of the lifecycle's trigger (migrations 5a1c8e3d7b46 and c5a8e1f4d729), with `freezes`."""
    old, new = (", ".join(f"{row}.{name}" for name in FIXED.split(", ")) for row in ("OLD", "NEW"))
    return f"""
        CREATE OR REPLACE FUNCTION planning.check_plan_version_move() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF ({old}) IS DISTINCT FROM ({new}) THEN
                RAISE EXCEPTION 'what a plan version was made from never changes' USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.revision <> OLD.revision + 1 OR (OLD.status, NEW.status) NOT IN (
                ('draft', 'in_review'),
                ('in_review', 'draft'),
                ('in_review', 'published'),
                ('published', 'superseded'),
                ('published', 'frozen')
            ) THEN
                RAISE EXCEPTION 'a plan version cannot go from % to %', OLD.status, NEW.status
                    USING ERRCODE = 'check_violation';
            END IF;
            IF (NEW.status <> 'in_review' AND (OLD.submitted_at, OLD.submitted_by)
                    IS DISTINCT FROM (NEW.submitted_at, NEW.submitted_by))
               OR (NEW.status <> 'published' AND (OLD.published_at, OLD.published_by)
                    IS DISTINCT FROM (NEW.published_at, NEW.published_by)) THEN
                RAISE EXCEPTION 'a move records only itself' USING ERRCODE = 'check_violation';
            END IF;{freezes}
            RETURN NEW;
        END
        $$
        """


FREEZES = f"""
            IF NEW.freezes_at IS DISTINCT FROM OLD.freezes_at THEN
                RAISE EXCEPTION 'nobody chooses when a plan version freezes' USING ERRCODE = 'check_violation';
            END IF;
            IF NEW.status = 'published' THEN
                NEW.freezes_at := {freezes_at("NEW")};
                IF NEW.freezes_at IS NOT NULL THEN
                    INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
                    VALUES (NEW.tenant_id, 'plan-freeze', NEW.id::text, NEW.freezes_at) ON CONFLICT DO NOTHING;
                END IF;
                INSERT INTO core.due_work (tenant_id, kind, item_id, due_at)
                VALUES (NEW.tenant_id, 'plan-accuracy', 'all', now()) ON CONFLICT DO NOTHING;
            END IF;"""  # noqa: S608 - fixed pieces

FREEZE = f"""
CREATE FUNCTION planning.freeze_due_plan(plan_version uuid, by_whom text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    tenant uuid := {TENANT};
BEGIN
    IF tenant IS NULL THEN
        RAISE EXCEPTION 'no tenant is bound' USING ERRCODE = '42501';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'the owner of this function must be bound by row-level security' USING ERRCODE = '42501';
    END IF;
    UPDATE planning.plan_versions v
    SET status = 'frozen', revision = v.revision + 1, frozen_at = now(), frozen_by = by_whom
    WHERE v.tenant_id = tenant AND v.id = plan_version AND v.status = 'published' AND v.freezes_at <= now();
    RETURN FOUND;
END
$$
"""  # noqa: S608
SIGNATURE = "planning.freeze_due_plan(uuid, text)"

ACCURACY = """
CREATE TABLE planning.plan_accuracy (
    tenant_id uuid NOT NULL,
    plan_version_id uuid NOT NULL,
    snapshot_version integer NOT NULL CHECK (snapshot_version >= 1),
    first_period date NOT NULL,
    periods integer NOT NULL CHECK (periods >= 1),
    measured_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, plan_version_id),
    FOREIGN KEY (tenant_id, plan_version_id) REFERENCES planning.plan_versions (tenant_id, id) ON DELETE CASCADE
)
"""
RESULTS = """
CREATE TABLE planning.fva_results (
    tenant_id uuid NOT NULL,
    plan_version_id uuid NOT NULL,
    demand_type text NOT NULL,          -- '': the run's series have none
    hierarchy text NOT NULL,            -- '': each series on its own, whose level is 0
    level smallint NOT NULL CHECK ((hierarchy = '') = (level = 0) AND level >= 0),
    adjuster text NOT NULL,             -- '': the row of the forecast and the plan themselves
    sold double precision[],
    forecast_error double precision[],
    plan_error double precision[],
    compared bigint[],
    missing bigint[],
    censored bigint[],
    gained double precision[],          -- of an adjuster: how much less error their edits left
    measured_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, plan_version_id, demand_type, hierarchy, level, adjuster),
    FOREIGN KEY (tenant_id, plan_version_id)
        REFERENCES planning.plan_accuracy (tenant_id, plan_version_id) ON DELETE CASCADE,
    CHECK ((adjuster = '') = (gained IS NULL)),
    CHECK ((adjuster = '') = (num_nulls(sold, forecast_error, plan_error, compared, missing, censored) = 0))
)
"""
TABLES = ("plan_accuracy", "fva_results")
# Read by the statements below.
READ_BY_ALL = ("planning.plan_versions", "planning.grid_loads", "forecasting.runs", "ingestion.demand_snapshots")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE planning.plan_versions ADD COLUMN freezes_at timestamptz")
    op.execute(ACCURACY)
    op.execute(RESULTS)
    for table in TABLES:
        for statement in tenant_isolation_statements(table, schema="planning"):
            op.execute(statement)
        op.execute(f"GRANT SELECT ON planning.{table} TO api_rt")
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON planning.{table} TO worker_rt")
    op.execute("GRANT SELECT (tenant_id, plan_version_id, adjuster, measured_at) ON planning.fva_results TO subject_rt")

    # The owner sees every tenant's rows only while row-level security is not forced on it.
    for table in READ_BY_ALL:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE planning.plan_versions DISABLE TRIGGER plan_versions_lifecycle")
    op.execute(
        f"UPDATE planning.plan_versions v SET freezes_at = {freezes_at('v')} WHERE v.status = 'published'"  # noqa: S608
    )
    op.execute("ALTER TABLE planning.plan_versions ENABLE TRIGGER plan_versions_lifecycle")
    op.execute(
        "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) "
        "SELECT tenant_id, 'plan-freeze', id::text, freezes_at FROM planning.plan_versions "
        "WHERE status = 'published' AND freezes_at IS NOT NULL ON CONFLICT DO NOTHING"
    )
    op.execute(
        "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) "
        "SELECT DISTINCT tenant_id, 'plan-accuracy', 'all', now() FROM planning.plan_versions "
        "WHERE status IN ('published', 'frozen') ON CONFLICT DO NOTHING"
    )
    for table in READ_BY_ALL:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    op.execute(move(FREEZES))
    op.execute(FREEZE)
    op.execute(f"REVOKE ALL ON FUNCTION {SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO worker_rt")


def downgrade() -> None:
    """The results go: they can be worked out again while the actuals are there. What froze stays frozen."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM core.due_work WHERE kind IN ('plan-freeze', 'plan-accuracy')")
    op.execute(f"DROP FUNCTION {SIGNATURE}")
    op.execute(move(""))
    op.execute("DROP TABLE planning.fva_results")
    op.execute("DROP TABLE planning.plan_accuracy")
    op.execute("ALTER TABLE planning.plan_versions DROP COLUMN freezes_at")
