"""sop, notifications: S&OP cycles with their stages, tasks and deadlines (issue #45, 05-planning-engine §7).

- `sop.cycles`: one for a scope and month, unless it was cancelled. It names its plan version, which only one running
  cycle has. When retention deletes the plan version, the cycle stays without it.
- `sop.stages`, `sop.stage_owners` and `sop.tasks`: the five stages of a cycle, who passes each, and what is to be done.
- `sop.stage_moves`: each stage that was passed or reopened, by whom, with the plan as it was. The API's role adds to it
  and changes nothing.
- `worker_rt` reads whom a deadline tells, and no title of a task. `subject_rt` reads who and when.
- A notice can be of a deadline (`deadline_soon`, `deadline_passed`): of a stage or a task of a cycle, or of a plan's
  demand review.

It only adds.

Revision ID: 9e4b7d1c6a25
Revises: c3f81d6a9e27
Create Date: 2026-12-29 23:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9e4b7d1c6a25"
down_revision: str | Sequence[str] | None = "7d2b5e9c4a16"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STAGE = "stage IN ('demand', 'supply', 'pre_sop', 'executive', 'publish')"
TABLES = (
    f"""
    CREATE TABLE sop.cycles (
        tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
        id uuid NOT NULL,
        scope text NOT NULL CHECK (scope ~ '^[a-z][a-z0-9_-]{{0,63}}$'),
        month date NOT NULL CHECK (extract(day FROM month) = 1),
        status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'published', 'cancelled')),
        stage text NOT NULL DEFAULT 'demand' CHECK ({STAGE}),
        revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
        plan_version_id uuid,
        plan_revision integer CHECK (plan_revision >= 1),
        created_at timestamptz NOT NULL DEFAULT now(),
        created_by text NOT NULL CHECK (created_by <> ''),
        ended_at timestamptz,
        PRIMARY KEY (tenant_id, id),
        FOREIGN KEY (tenant_id, plan_version_id)
            REFERENCES planning.plan_versions (tenant_id, id) ON DELETE SET NULL (plan_version_id),
        CONSTRAINT cycles_end CHECK ((status = 'running') = (ended_at IS NULL))
    )
    """,
    "CREATE UNIQUE INDEX cycles_month ON sop.cycles (tenant_id, scope, month) WHERE status <> 'cancelled'",
    "CREATE UNIQUE INDEX cycles_plan ON sop.cycles (tenant_id, plan_version_id) WHERE status = 'running'",
    "CREATE INDEX cycles_of_plan ON sop.cycles (tenant_id, plan_version_id)",  # for the foreign key
    "CREATE INDEX cycles_newest ON sop.cycles (tenant_id, created_at DESC, id DESC)",
    f"""
    CREATE TABLE sop.stages (
        tenant_id uuid NOT NULL,
        cycle_id uuid NOT NULL,
        stage text NOT NULL CHECK ({STAGE}),
        due_at timestamptz NOT NULL,
        round integer NOT NULL DEFAULT 1 CHECK (round >= 1),
        passed_at timestamptz,
        passed_by text CHECK (passed_by <> ''),
        PRIMARY KEY (tenant_id, cycle_id, stage),
        FOREIGN KEY (tenant_id, cycle_id) REFERENCES sop.cycles (tenant_id, id) ON DELETE CASCADE,
        CONSTRAINT stages_passed CHECK ((passed_at IS NULL) = (passed_by IS NULL))
    )
    """,
    """
    CREATE TABLE sop.stage_owners (
        tenant_id uuid NOT NULL,
        cycle_id uuid NOT NULL,
        stage text NOT NULL,
        user_id text NOT NULL CHECK (user_id <> ''),
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id, cycle_id, stage, user_id),
        FOREIGN KEY (tenant_id, cycle_id, stage)
            REFERENCES sop.stages (tenant_id, cycle_id, stage) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE sop.tasks (
        tenant_id uuid NOT NULL,
        id uuid NOT NULL,
        cycle_id uuid NOT NULL,
        stage text NOT NULL,
        title text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
        assignee text NOT NULL CHECK (assignee <> ''),
        due_at timestamptz,
        status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'cancelled')),
        created_at timestamptz NOT NULL DEFAULT now(),
        created_by text NOT NULL CHECK (created_by <> ''),
        ended_at timestamptz,
        ended_by text CHECK (ended_by <> ''),
        PRIMARY KEY (tenant_id, id),
        FOREIGN KEY (tenant_id, cycle_id, stage)
            REFERENCES sop.stages (tenant_id, cycle_id, stage) ON DELETE CASCADE,
        CONSTRAINT tasks_end CHECK (
            (status = 'open') = (ended_at IS NULL) AND (ended_at IS NULL) = (ended_by IS NULL)
        )
    )
    """,
    "CREATE INDEX tasks_of_stage ON sop.tasks (tenant_id, cycle_id, stage)",
    """
    CREATE TABLE sop.stage_moves (
        tenant_id uuid NOT NULL,
        id uuid NOT NULL,
        cycle_id uuid NOT NULL,
        stage text NOT NULL,
        kind text NOT NULL CHECK (kind IN ('passed', 'reopened')),
        round integer NOT NULL CHECK (round >= 1),
        plan_version_id uuid,               -- no reference: retention deletes plan versions
        plan_revision integer,
        reason text CHECK (length(reason) BETWEEN 1 AND 1000),
        made_at timestamptz NOT NULL DEFAULT now(),
        made_by text NOT NULL CHECK (made_by <> ''),
        PRIMARY KEY (tenant_id, id),
        FOREIGN KEY (tenant_id, cycle_id, stage)
            REFERENCES sop.stages (tenant_id, cycle_id, stage) ON DELETE CASCADE,
        CONSTRAINT stage_moves_reason CHECK ((kind = 'reopened') = (reason IS NOT NULL))
    )
    """,
    "CREATE INDEX stage_moves_of_cycle ON sop.stage_moves (tenant_id, cycle_id, stage)",
)
GRANTS = (
    ("SELECT, INSERT (tenant_id, id, scope, month, created_by) ON sop.cycles", "api_rt"),
    ("UPDATE (status, stage, revision, plan_version_id, plan_revision, ended_at) ON sop.cycles", "api_rt"),
    ("SELECT, INSERT (tenant_id, cycle_id, stage, due_at) ON sop.stages", "api_rt"),
    ("UPDATE (due_at, round, passed_at, passed_by) ON sop.stages", "api_rt"),
    ("SELECT, DELETE, INSERT (tenant_id, cycle_id, stage, user_id) ON sop.stage_owners", "api_rt"),
    ("SELECT, INSERT (tenant_id, id, cycle_id, stage, title, assignee, due_at, created_by) ON sop.tasks", "api_rt"),
    ("UPDATE (title, assignee, due_at, status, ended_at, ended_by) ON sop.tasks", "api_rt"),
    (
        "SELECT, INSERT (tenant_id, id, cycle_id, stage, kind, round, plan_version_id, plan_revision, reason, made_by) "
        "ON sop.stage_moves",
        "api_rt",
    ),
    ("SELECT (tenant_id, id, scope, status, plan_version_id) ON sop.cycles", "worker_rt"),
    ("SELECT (tenant_id, cycle_id, stage, due_at, round, passed_at) ON sop.stages", "worker_rt"),
    ("SELECT (tenant_id, cycle_id, stage, user_id) ON sop.stage_owners", "worker_rt"),
    ("SELECT (tenant_id, id, cycle_id, stage, assignee, due_at, status) ON sop.tasks", "worker_rt"),
    ("SELECT ON planning.demand_reviews", "worker_rt"),
    ("SELECT ON planning.demand_review_owners", "worker_rt"),
    ("SELECT ON planning.demand_review_sign_offs", "worker_rt"),
    ("SELECT (tenant_id, id, created_by, created_at) ON sop.cycles", "subject_rt"),
    ("SELECT (tenant_id, cycle_id, stage, passed_by, passed_at) ON sop.stages", "subject_rt"),
    ("SELECT (tenant_id, cycle_id, stage, user_id, created_at) ON sop.stage_owners", "subject_rt"),
    ("SELECT (tenant_id, id, assignee, created_by, created_at, ended_by, ended_at) ON sop.tasks", "subject_rt"),
    ("SELECT (tenant_id, id, stage, kind, made_by, made_at) ON sop.stage_moves", "subject_rt"),
)

# Every kind of notice there is, as 7d2b5e9c4a16 left them, and the two of deadlines.
_EARLIER = """
    (kind IN ('run_completed', 'run_failed') AND run_id IS NOT NULL AND num_nonnulls(plan_version_id, comment_id) = 0)
    OR (kind IN ('comment_mention', 'comment_reply') AND run_id IS NULL
        AND num_nonnulls(plan_version_id, comment_id) = 2)
    OR (kind IN ('sso_ending', 'support_requested', 'support_opened')
        AND num_nonnulls(run_id, plan_version_id, comment_id) = 0)
"""
BEFORE = f"""
    (calculation_id IS NULL AND ({_EARLIER}))
    OR (kind = 'urgent_purchases' AND calculation_id IS NOT NULL
        AND num_nonnulls(run_id, plan_version_id, comment_id) = 0)
"""
DEADLINES = "'deadline_soon', 'deadline_passed'"
AFTER = f"""
    (num_nonnulls(sop_cycle_id, sop_stage, sop_task_id) = 0 AND ({BEFORE}))
    OR (kind IN ({DEADLINES}) AND num_nonnulls(run_id, comment_id, calculation_id) = 0
        AND num_nonnulls(plan_version_id, sop_cycle_id) >= 1 AND (sop_cycle_id IS NULL) = (sop_stage IS NULL)
        AND (sop_task_id IS NULL OR sop_cycle_id IS NOT NULL))
"""
CHOSEN = (  # the others: always told
    "'run_completed', 'run_failed', 'comment_mention', 'comment_reply', 'sso_ending', 'urgent_purchases'"
)


def _kinds(notices: str, preferences: str) -> None:
    for table, check in (("notices", notices), ("preferences", preferences)):
        op.execute(
            f"ALTER TABLE notifications.{table} DROP CONSTRAINT {table}_kind_check, "
            f"ADD CONSTRAINT {table}_kind_check CHECK ({check})"
        )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("CREATE SCHEMA sop")
    op.execute("GRANT USAGE ON SCHEMA sop TO api_rt, worker_rt, subject_rt")
    for statement in TABLES:
        op.execute(statement)
    for table in ("cycles", "stages", "stage_owners", "tasks", "stage_moves"):
        for statement in tenant_isolation_statements(table, schema="sop"):
            op.execute(statement)
    for grant, role in GRANTS:
        op.execute(f"GRANT {grant} TO {role}")
    op.execute(
        "ALTER TABLE notifications.notices ADD COLUMN sop_cycle_id uuid, ADD COLUMN sop_stage text, "
        "ADD COLUMN sop_task_id uuid"
    )
    _kinds(AFTER, f"kind IN ({CHOSEN}, {DEADLINES})")


def downgrade() -> None:
    """The cycles go, with the record of who passed what. The plans stay in the state they reached. No deadline is told
    any more."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in ("notices", "preferences"):  # of every tenant: the owner is under row-level security too
        op.execute(f"ALTER TABLE notifications.{table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"DELETE FROM notifications.{table} WHERE kind IN ({DEADLINES})")  # noqa: S608 - constants
        op.execute(f"ALTER TABLE notifications.{table} FORCE ROW LEVEL SECURITY")
    _kinds(BEFORE, f"kind IN ({CHOSEN})")
    op.execute(
        "ALTER TABLE notifications.notices DROP COLUMN sop_cycle_id, DROP COLUMN sop_stage, DROP COLUMN sop_task_id"
    )
    for table in ("demand_reviews", "demand_review_owners", "demand_review_sign_offs"):
        op.execute(f"REVOKE SELECT ON planning.{table} FROM worker_rt")  # noqa: S608 - constants
    for table in ("stage_moves", "tasks", "stage_owners", "stages", "cycles"):
        op.execute(f"DROP TABLE sop.{table}")
    op.execute("DROP SCHEMA sop")
    op.execute("DELETE FROM core.due_work WHERE kind IN ('sop-deadline', 'demand-review-deadline')")
