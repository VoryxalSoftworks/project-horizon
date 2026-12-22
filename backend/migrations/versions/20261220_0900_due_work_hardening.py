"""Harden `core.due_work`, the one tenant table without RLS (issue #280, ADR-0020).

- `api_rt` holds only the column privileges its statements need (`horizon.core.schedules`): it reads every column,
  inserts the key and the due time, updates the due time, the lease and the failure count, and deletes rows. It
  cannot change a row's tenant, kind or item.
- A row's tenant must exist, and goes with it: `tenant_id` references `tenancy.tenants` with `ON DELETE CASCADE`,
  so whatever deletes a tenant (offboarding, #121) deletes its due rows in the same transaction. Rows of tenants
  that do not exist are deleted first.

Revision ID: d5f2b8a4c106
Revises: 8f2d6b4a1c93
Create Date: 2026-12-20 09:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d5f2b8a4c106"
down_revision: str | Sequence[str] | None = "8f2d6b4a1c93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "DELETE FROM core.due_work d WHERE NOT EXISTS (SELECT 1 FROM tenancy.tenants t WHERE t.id = d.tenant_id)"
    )
    op.execute(
        "ALTER TABLE core.due_work ADD CONSTRAINT due_work_tenant_fkey "
        "FOREIGN KEY (tenant_id) REFERENCES tenancy.tenants (id) ON DELETE CASCADE"
    )
    op.execute("REVOKE ALL ON core.due_work FROM api_rt")
    op.execute("GRANT SELECT (tenant_id, kind, item_id, due_at, leased_until, attempts) ON core.due_work TO api_rt")
    op.execute("GRANT INSERT (tenant_id, kind, item_id, due_at) ON core.due_work TO api_rt")
    op.execute("GRANT UPDATE (due_at, leased_until, attempts) ON core.due_work TO api_rt")
    op.execute("GRANT DELETE ON core.due_work TO api_rt")


def downgrade() -> None:
    op.execute("REVOKE ALL ON core.due_work FROM api_rt")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON core.due_work TO api_rt")
    op.execute("ALTER TABLE core.due_work DROP CONSTRAINT due_work_tenant_fkey")
