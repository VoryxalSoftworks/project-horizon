"""planning, notifications: comments on a plan, and what is told of them (issue #108, 05-planning-engine §5.7).

- `planning.comments`: a comment on cells or on an event of the log of edits, or a reply to one. It never changes but
  to lose its text, once: a comment that was deleted.
- `planning.comment_mentions`: whom a comment names. Its text has only the places of the mentions.
- Both go with their plan version, by foreign key.
- A notice is of a forecast run or of a comment. `worker_rt` reads whom to tell, and no text.
- `subject_rt` reads who wrote a comment and when, and not the text; it deletes the mentions of a user.

Revision ID: 6b9e2d4f7a18
Revises: 2f8c6a1e9b35
Create Date: 2026-12-28 10:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "6b9e2d4f7a18"
down_revision: str | Sequence[str] | None = "2f8c6a1e9b35"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WRITTEN = (
    "tenant_id, id, plan_version_id, root_id, adjustment_id, scope, scope_key, first_period, last_period, "
    "demand_type, body, created_by"
)
IDS = "tenant_id, id, plan_version_id, root_id, adjustment_id, created_by, created_at, deleted_at"
GRANTS = (
    ("SELECT ON planning.comments", "api_rt"),
    (f"INSERT ({WRITTEN}) ON planning.comments", "api_rt"),
    ("UPDATE (body, deleted_at) ON planning.comments", "api_rt"),
    ("SELECT, INSERT (tenant_id, comment_id, place, user_id), DELETE ON planning.comment_mentions", "api_rt"),
    (f"SELECT ({IDS}) ON planning.comments", "worker_rt"),
    ("SELECT ON planning.comment_mentions", "worker_rt"),
    ("SELECT (tenant_id, id, plan_version_id, created_by, created_at) ON planning.comments", "subject_rt"),
    ("SELECT, DELETE ON planning.comment_mentions", "subject_rt"),
)
RUN_KINDS = "'run_completed', 'run_failed'"
COMMENT_KINDS = "'comment_mention', 'comment_reply'"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE planning.comments (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            root_id uuid,
            adjustment_id uuid,
            scope jsonb CHECK (jsonb_typeof(scope) = 'array'),
            scope_key text CHECK (scope_key ~ '^[0-9a-f]{64}$'),
            first_period date,
            last_period date,
            demand_type text CHECK (demand_type IN ('order', 'shipment', 'invoice', 'pos')),
            body text CHECK (length(body) BETWEEN 1 AND 2000),
            created_by text NOT NULL CHECK (created_by <> ''),
            created_at timestamptz NOT NULL DEFAULT now(),
            deleted_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, plan_version_id, id),
            FOREIGN KEY (tenant_id, plan_version_id)
                REFERENCES planning.plan_versions (tenant_id, id) ON DELETE CASCADE,
            FOREIGN KEY (tenant_id, plan_version_id, root_id)
                REFERENCES planning.comments (tenant_id, plan_version_id, id) ON DELETE CASCADE,
            FOREIGN KEY (tenant_id, adjustment_id)
                REFERENCES planning.adjustments (tenant_id, id) ON DELETE CASCADE,
            CONSTRAINT comments_on_one_thing CHECK (num_nonnulls(root_id, adjustment_id, scope_key) = 1),
            CONSTRAINT comments_cell_is_whole CHECK (
                num_nonnulls(scope, scope_key, first_period, last_period) IN (0, 4)
                AND last_period >= first_period AND (scope_key IS NOT NULL OR demand_type IS NULL)
            ),
            CONSTRAINT comments_deleted_have_no_text CHECK ((body IS NULL) = (deleted_at IS NOT NULL))
        )
        """
    )
    op.execute("CREATE INDEX ix_comments_newest ON planning.comments (tenant_id, plan_version_id, root_id, id)")
    op.execute(
        "CREATE INDEX ix_comments_cell ON planning.comments (tenant_id, plan_version_id, scope_key, id) "
        "WHERE scope_key IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX ix_comments_adjustment ON planning.comments (tenant_id, adjustment_id, id) "
        "WHERE adjustment_id IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_comments_author ON planning.comments (tenant_id, created_by, created_at)")
    op.execute(
        """
        CREATE FUNCTION planning.check_comment_only_loses_its_text() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.deleted_at IS NOT NULL OR NEW.deleted_at IS NULL
               OR to_jsonb(OLD) - '{body,deleted_at}'::text[]
                  IS DISTINCT FROM to_jsonb(NEW) - '{body,deleted_at}'::text[] THEN
                RAISE EXCEPTION 'a comment never changes, and is deleted once' USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER comments_delete BEFORE UPDATE ON planning.comments "
        "FOR EACH ROW EXECUTE FUNCTION planning.check_comment_only_loses_its_text()"
    )
    op.execute(
        """
        CREATE TABLE planning.comment_mentions (
            tenant_id uuid NOT NULL,
            comment_id uuid NOT NULL,
            place smallint NOT NULL CHECK (place BETWEEN 1 AND 10),
            user_id text NOT NULL CHECK (user_id <> ''),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, comment_id, place),
            UNIQUE (tenant_id, comment_id, user_id),
            FOREIGN KEY (tenant_id, comment_id) REFERENCES planning.comments (tenant_id, id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX ix_comment_mentions_user ON planning.comment_mentions (tenant_id, user_id)")
    for table in ("comments", "comment_mentions"):
        for statement in tenant_isolation_statements(table, schema="planning"):
            op.execute(statement)
    for grant, role in GRANTS:
        op.execute(f"GRANT {grant} TO {role}")

    op.execute(
        f"""
        ALTER TABLE notifications.notices
            ALTER COLUMN run_id DROP NOT NULL,
            ADD COLUMN plan_version_id uuid,
            ADD COLUMN comment_id uuid,
            DROP CONSTRAINT notices_kind_check,
            ADD CONSTRAINT notices_kind_check CHECK (
                (kind IN ({RUN_KINDS}) AND run_id IS NOT NULL AND num_nonnulls(plan_version_id, comment_id) = 0)
                OR (kind IN ({COMMENT_KINDS}) AND run_id IS NULL AND num_nonnulls(plan_version_id, comment_id) = 2)
            )
        """
    )
    op.execute(
        f"""
        ALTER TABLE notifications.preferences
            DROP CONSTRAINT preferences_kind_check,
            ADD CONSTRAINT preferences_kind_check CHECK (kind IN ({RUN_KINDS}, {COMMENT_KINDS}))
        """
    )


def downgrade() -> None:
    """The comments go, with what was told of them and where users wanted it."""
    for table in ("notices", "preferences"):  # of every tenant: the owner is under row-level security too
        op.execute(f"ALTER TABLE notifications.{table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"DELETE FROM notifications.{table} WHERE kind IN ({COMMENT_KINDS})")  # noqa: S608 - constants
        op.execute(f"ALTER TABLE notifications.{table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        ALTER TABLE notifications.preferences
            DROP CONSTRAINT preferences_kind_check,
            ADD CONSTRAINT preferences_kind_check CHECK (kind IN ({RUN_KINDS}))
        """
    )
    op.execute(
        f"""
        ALTER TABLE notifications.notices
            DROP CONSTRAINT notices_kind_check,
            ADD CONSTRAINT notices_kind_check CHECK (kind IN ({RUN_KINDS})),
            DROP COLUMN comment_id,
            DROP COLUMN plan_version_id,
            ALTER COLUMN run_id SET NOT NULL
        """
    )
    op.execute("DROP TABLE planning.comment_mentions")
    op.execute("DROP TABLE planning.comments")
    op.execute("DROP FUNCTION planning.check_comment_only_loses_its_text()")
