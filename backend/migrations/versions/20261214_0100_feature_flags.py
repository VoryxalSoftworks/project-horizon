"""tenancy: a tenant's choices of feature flags (#80).

`tenancy.feature_flags` holds one row per flag a tenant admin turned on or off; no row means the flag's default
in the environment. The flags themselves are defined in code (`tenancy.domain.flags`), so the key is not a
foreign key: a choice for a flag that was removed is ignored. A tenant table under forced RLS: the API reads and
writes it, the worker reads it, nobody deletes.

Revision ID: 5e2b8c4a7f19
Revises: c3a9d5e7f214
Create Date: 2026-12-14 01:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5e2b8c4a7f19"
down_revision: str | Sequence[str] | None = "c3a9d5e7f214"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {"api_rt": "SELECT, INSERT, UPDATE", "worker_rt": "SELECT"}


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE tenancy.feature_flags (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            key text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_]{0,39}\\.[a-z][a-z0-9_]{0,59}$'),
            enabled boolean NOT NULL,
            changed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, key)
        )
        """
    )
    for statement in tenant_isolation_statements("feature_flags", schema="tenancy"):
        op.execute(statement)
    for role, privileges in GRANTS.items():
        op.execute(f"GRANT {privileges} ON tenancy.feature_flags TO {role}")


def downgrade() -> None:
    op.execute("DROP TABLE tenancy.feature_flags")
