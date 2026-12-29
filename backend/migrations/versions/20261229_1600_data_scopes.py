"""tenancy: the part of the planning data that a member may see and edit (issue #562, 08 §3).

`tenancy.data_scopes` has a row for each change of a member's scope, a tenant table under forced RLS. The newest one of
a user counts; one without limits says that the scope was taken away. Rows are only added, so the table is the history
of who could see what. They are of the user and not of the membership: removing a member never widens a token that
still works. `seq` orders them, since the clocks of two API processes may differ.

`worker_rt` tells people of comments, and only those who see what a comment is on: it reads the scopes, not who set
them, and the cells of a comment, never its text.

Revision ID: 9a4d7e2b6c13
Revises: d4f8a1c36b72
Create Date: 2026-12-29 16:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9a4d7e2b6c13"
down_revision: str | Sequence[str] | None = "d4f8a1c36b72"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE tenancy.data_scopes (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            seq bigint GENERATED ALWAYS AS IDENTITY,
            user_id text NOT NULL CHECK (length(user_id) BETWEEN 1 AND 255),
            limits jsonb NOT NULL CHECK (jsonb_typeof(limits) = 'array' AND jsonb_array_length(limits) <= 4),
            set_by text NOT NULL CHECK (length(set_by) BETWEEN 1 AND 255),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id)
        )
        """
    )
    op.execute("CREATE INDEX data_scopes_newest ON tenancy.data_scopes (tenant_id, user_id, seq DESC)")
    for statement in tenant_isolation_statements("data_scopes", schema="tenancy"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT ON tenancy.data_scopes TO api_rt")
    op.execute("GRANT SELECT ON tenancy.data_scopes TO subject_rt")
    op.execute("GRANT SELECT (tenant_id, id, seq, user_id, limits) ON tenancy.data_scopes TO worker_rt")
    op.execute("GRANT SELECT (scope) ON planning.comments TO worker_rt")


def downgrade() -> None:
    op.execute("REVOKE SELECT (scope) ON planning.comments FROM worker_rt")
    op.execute("DROP TABLE tenancy.data_scopes")
