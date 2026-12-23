"""planning: plan versions, and the forecast runs they are built on (issue #29, 05-planning-engine §2).

- `forecasting.run_pins`: the runs that plans are built on. Projection retention keeps them (02-data-platform §4.4).
  The API adds them and nobody removes one.
- `planning.plan_versions`: a version, its run and its state. The foreign key to the pin means no version can exist
  whose run retention may delete. The API may change only the state, its revision and who moved it when; the trigger
  refuses a move that the lifecycle does not have, or that rewrites an earlier one, whoever makes it. A scope has at
  most one published version.
- `planning.plan_version_hierarchies`: the hierarchy versions a plan version was made with (01-domain-model §5).
  Another trigger takes them only before its first move.

Revision ID: 5a1c8e3d7b46
Revises: 9c3e7a1d5b28
Create Date: 2026-12-24 01:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5a1c8e3d7b46"
down_revision: str | Sequence[str] | None = "9c3e7a1d5b28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FIXED = "tenant_id, id, scope, version, name, run_id, created_by, created_at"
MOVED = "status, revision, submitted_at, submitted_by, published_at, published_by, superseded_at, frozen_at, frozen_by"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE forecasting.run_pins (
            tenant_id uuid NOT NULL,
            run_id uuid NOT NULL,
            pinned_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, run_id),
            FOREIGN KEY (tenant_id, run_id) REFERENCES forecasting.runs (tenant_id, id)
        )
        """
    )
    op.execute("CREATE SCHEMA planning")
    op.execute(
        """
        CREATE TABLE planning.plan_versions (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            scope text NOT NULL CHECK (scope ~ '^[a-z][a-z0-9_-]{0,63}$'),
            version integer NOT NULL CHECK (version >= 1),
            name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
            run_id uuid NOT NULL,
            created_by text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            status text NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'in_review', 'published', 'superseded', 'frozen')),
            revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
            submitted_at timestamptz,
            submitted_by text,
            published_at timestamptz,
            published_by text,
            superseded_at timestamptz,
            frozen_at timestamptz,
            frozen_by text,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, scope, version),
            FOREIGN KEY (tenant_id, run_id) REFERENCES forecasting.run_pins (tenant_id, run_id),
            CHECK ((submitted_at IS NULL) = (submitted_by IS NULL)),
            CHECK ((published_at IS NULL) = (published_by IS NULL)),
            CHECK ((frozen_at IS NULL) = (frozen_by IS NULL)),
            CHECK (status = 'draft' OR submitted_at IS NOT NULL),
            CHECK ((status IN ('published', 'superseded', 'frozen')) = (published_at IS NOT NULL)),
            CHECK ((status = 'superseded') = (superseded_at IS NOT NULL)),
            CHECK ((status = 'frozen') = (frozen_at IS NOT NULL))
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX one_published_plan_version ON planning.plan_versions (tenant_id, scope) "
        "WHERE status = 'published'"
    )
    op.execute("CREATE INDEX ix_plan_versions_newest ON planning.plan_versions (tenant_id, created_at, id)")
    op.execute(
        f"""
        CREATE FUNCTION planning.check_plan_version_move() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF ({", ".join(f"OLD.{name}" for name in FIXED.split(", "))})
               IS DISTINCT FROM ({", ".join(f"NEW.{name}" for name in FIXED.split(", "))}) THEN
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
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER plan_versions_lifecycle BEFORE UPDATE ON planning.plan_versions "
        "FOR EACH ROW EXECUTE FUNCTION planning.check_plan_version_move()"
    )
    op.execute(
        """
        CREATE TABLE planning.plan_version_hierarchies (
            tenant_id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            hierarchy text NOT NULL,
            version integer NOT NULL CHECK (version >= 1),
            hierarchy_version_id uuid NOT NULL,
            PRIMARY KEY (tenant_id, plan_version_id, hierarchy),
            FOREIGN KEY (tenant_id, plan_version_id) REFERENCES planning.plan_versions (tenant_id, id),
            FOREIGN KEY (tenant_id, hierarchy_version_id) REFERENCES catalog.hierarchy_versions (tenant_id, id)
        )
        """
    )
    op.execute(
        """
        CREATE FUNCTION planning.check_plan_version_is_new() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM planning.plan_versions v
                WHERE v.tenant_id = NEW.tenant_id AND v.id = NEW.plan_version_id AND v.revision = 1
            ) THEN
                RAISE EXCEPTION 'what a plan version was made from never changes' USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END
        $$
        """
    )
    # After the row, so that row-level security refuses another tenant's first.
    op.execute(
        "CREATE TRIGGER plan_version_hierarchies_fixed AFTER INSERT ON planning.plan_version_hierarchies "
        "FOR EACH ROW EXECUTE FUNCTION planning.check_plan_version_is_new()"
    )
    for schema, table in (
        ("forecasting", "run_pins"),
        ("planning", "plan_versions"),
        ("planning", "plan_version_hierarchies"),
    ):
        for statement in tenant_isolation_statements(table, schema=schema):
            op.execute(statement)
    op.execute("GRANT USAGE ON SCHEMA planning TO api_rt")
    op.execute("GRANT SELECT, INSERT ON forecasting.run_pins, planning.plan_version_hierarchies TO api_rt")
    op.execute("GRANT SELECT ON forecasting.run_pins TO worker_rt")
    op.execute("GRANT SELECT ON planning.plan_versions TO api_rt")
    created = FIXED.removesuffix(", created_at")  # the state starts as a draft, now
    op.execute(f"GRANT INSERT ({created}) ON planning.plan_versions TO api_rt")
    op.execute(f"GRANT UPDATE ({MOVED}) ON planning.plan_versions TO api_rt")


def downgrade() -> None:
    op.execute("DROP SCHEMA planning CASCADE")
    op.execute("DROP TABLE forecasting.run_pins")
