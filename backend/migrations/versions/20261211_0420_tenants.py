"""tenants: the tenancy schema and its tenants table, under forced RLS keyed on the tenant's own id.

A runtime bound to a tenant (`app.tenant_id`, SET LOCAL) sees only that tenant's row and can insert only
that row: listing tenants is not possible for the runtime roles. The API creates tenants (INSERT); the
worker only reads its own.

Revision ID: 3f6b2c1d9e47
Revises: 525bef16b467
Create Date: 2026-12-11 04:20:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "3f6b2c1d9e47"
down_revision: str | Sequence[str] | None = "525bef16b467"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA tenancy")
    op.execute("GRANT USAGE ON SCHEMA tenancy TO api_rt, worker_rt")
    op.execute(
        """
        CREATE TABLE tenancy.tenants (
            id uuid PRIMARY KEY,
            slug text NOT NULL CONSTRAINT tenants_slug_key UNIQUE
                CONSTRAINT tenants_slug_format CHECK (slug ~ '^[a-z][a-z0-9-]{2,39}$'),
            name text NOT NULL CONSTRAINT tenants_name_length CHECK (char_length(name) BETWEEN 1 AND 200),
            status text NOT NULL DEFAULT 'active' CONSTRAINT tenants_status CHECK (status IN ('active', 'suspended')),
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    for statement in tenant_isolation_statements("tenants", schema="tenancy", column="id"):
        op.execute(statement)
    op.execute("GRANT SELECT, INSERT ON tenancy.tenants TO api_rt")
    op.execute("GRANT SELECT ON tenancy.tenants TO worker_rt")


def downgrade() -> None:
    op.execute("DROP TABLE tenancy.tenants")
    op.execute("DROP SCHEMA tenancy")  # fails, rather than drop it too, if anything else is in the schema
