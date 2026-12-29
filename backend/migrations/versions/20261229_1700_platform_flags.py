"""tenancy: the platform's decisions on a tenant's feature flags (issue #549).

- `tenancy.platform_flags` holds what a platform admin decided on a flag for one tenant. It wins over the tenant's own
  choice in `tenancy.feature_flags`. `enabled` is null once the decision was given back: the row stays, so `version`
  never starts again and nobody needs to delete. As there, the key is no foreign key: the flags are defined in code.
- A table of its own, so that the database refuses the API's role a decision of the platform.
- `console_rt` reads both tables and writes this one, one tenant at a time under `tenant_isolation`. It cannot change
  which tenant or flag a row is of.

Revision ID: 9b4e7d2c6a15
Revises: d4f8a1c36b72
Create Date: 2026-12-29 17:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9b4e7d2c6a15"
down_revision: str | Sequence[str] | None = "d4f8a1c36b72"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE tenancy.platform_flags (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            key text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_]{0,39}\\.[a-z][a-z0-9_]{0,59}$'),
            enabled boolean,
            version integer NOT NULL CHECK (version >= 0),
            changed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, key)
        )
        """
    )
    for statement in tenant_isolation_statements("platform_flags", schema="tenancy"):
        op.execute(statement)
    op.execute("GRANT SELECT ON tenancy.platform_flags TO api_rt, worker_rt")
    op.execute("GRANT SELECT, INSERT, UPDATE (enabled, version, changed_at) ON tenancy.platform_flags TO console_rt")
    op.execute("GRANT SELECT ON tenancy.feature_flags TO console_rt")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON tenancy.feature_flags FROM console_rt")
    op.execute("DROP TABLE tenancy.platform_flags")
