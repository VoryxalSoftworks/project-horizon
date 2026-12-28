"""planning: the demand review of a plan version (issue #110, 05-planning-engine §2.1).

- `planning.demand_reviews`: one per plan version, with its deadline and its round. A round is over when its owners
  change or the plan goes back to draft.
- `planning.demand_review_owners`: who has to sign in each round. Never changed.
- `planning.demand_review_sign_offs`: which owner signed off which event of the log of edits, and when. Never changed,
  also when it no longer counts. By foreign key, only an owner of the round has one.
- All go with their plan version. `subject_rt` reads who and when.

Revision ID: 8d3f5b1c7e64
Revises: d4a7c1e93f56
Create Date: 2026-12-28 13:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "8d3f5b1c7e64"
down_revision: str | Sequence[str] | None = "d4a7c1e93f56"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = (
    ("SELECT, INSERT (tenant_id, plan_version_id, due_at, round, set_by) ON planning.demand_reviews", "api_rt"),
    ("UPDATE (due_at, round, set_by, set_at) ON planning.demand_reviews", "api_rt"),
    ("SELECT, INSERT (tenant_id, plan_version_id, round, user_id) ON planning.demand_review_owners", "api_rt"),
    ("SELECT, INSERT (tenant_id, plan_version_id, round, seq, user_id) ON planning.demand_review_sign_offs", "api_rt"),
    ("SELECT (tenant_id, plan_version_id, set_by, set_at) ON planning.demand_reviews", "subject_rt"),
    ("SELECT (tenant_id, plan_version_id, user_id, created_at) ON planning.demand_review_owners", "subject_rt"),
    ("SELECT (tenant_id, plan_version_id, user_id, signed_at) ON planning.demand_review_sign_offs", "subject_rt"),
)


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE planning.demand_reviews (
            tenant_id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            due_at timestamptz NOT NULL,
            round integer NOT NULL CHECK (round >= 1),
            set_by text NOT NULL CHECK (set_by <> ''),
            set_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, plan_version_id),
            FOREIGN KEY (tenant_id, plan_version_id)
                REFERENCES planning.plan_versions (tenant_id, id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE TABLE planning.demand_review_owners (
            tenant_id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            round integer NOT NULL,
            user_id text NOT NULL CHECK (user_id <> ''),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, plan_version_id, round, user_id),
            FOREIGN KEY (tenant_id, plan_version_id)
                REFERENCES planning.demand_reviews (tenant_id, plan_version_id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE TABLE planning.demand_review_sign_offs (
            tenant_id uuid NOT NULL,
            plan_version_id uuid NOT NULL,
            round integer NOT NULL,
            seq integer NOT NULL CHECK (seq >= 0),
            user_id text NOT NULL,
            signed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, plan_version_id, round, seq, user_id),
            FOREIGN KEY (tenant_id, plan_version_id, round, user_id)
                REFERENCES planning.demand_review_owners (tenant_id, plan_version_id, round, user_id) ON DELETE CASCADE
        )
        """
    )
    for table in ("demand_reviews", "demand_review_owners", "demand_review_sign_offs"):
        for statement in tenant_isolation_statements(table, schema="planning"):
            op.execute(statement)
    for grant, role in GRANTS:
        op.execute(f"GRANT {grant} TO {role}")


def downgrade() -> None:
    """The reviews go, with the record of who signed. The plans stay in the state they reached."""
    op.execute("DROP TABLE planning.demand_review_sign_offs")
    op.execute("DROP TABLE planning.demand_review_owners")
    op.execute("DROP TABLE planning.demand_reviews")
