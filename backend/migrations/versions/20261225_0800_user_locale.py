"""identity: a user's preferences in a tenant, the language of the web app first (issue #240)

`identity.user_preferences` has a row once the user has chosen. RLS keeps tenants apart; the API reads and writes only
the row of the token's user. A new language needs a migration that widens the check.

Revision ID: 5b8e2d6f0a94
Revises: 3f9c1d7a5e28
Create Date: 2026-12-25 08:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5b8e2d6f0a94"
down_revision: str | Sequence[str] | None = "3f9c1d7a5e28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE identity.user_preferences (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            user_id text NOT NULL CHECK (user_id <> ''),
            locale text NOT NULL CHECK (locale IN ('pt-BR', 'en', 'es-419')),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, user_id)
        )
        """
    )
    for statement in tenant_isolation_statements("user_preferences", schema="identity"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT, UPDATE (locale, updated_at) ON identity.user_preferences TO api_rt")


def downgrade() -> None:
    op.execute("DROP TABLE identity.user_preferences")
