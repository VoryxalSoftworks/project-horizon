"""tenancy: enrol the tenants that exist in the daily comparison of members (issue #511, ADR-0023).

It writes rows only: each tenant that is not erased, nor being erased, gets its `('members-sync', 'members')` row of
`core.due_work`, due the next day at the tenant's own second of the window (22:00 to 02:00 UTC). By then the scheduler
that knows the kind is there. `create-tenant` enrols the tenants made from now on. The second is the one that
`tenancy.domain.members_sync.next_sync` computes: the last 32 bits of the tenant's id, modulo the window.

Revision ID: d4a7c1e93f56
Revises: 6b9e2d4f7a18
Create Date: 2026-12-28 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d4a7c1e93f56"
down_revision: str | Sequence[str] | None = "6b9e2d4f7a18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE tenancy.tenants NO FORCE ROW LEVEL SECURITY")  # the owner reads every tenant, here only
    op.execute(
        "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) "
        "SELECT id, 'members-sync', 'members', "
        "(date_trunc('day', now() AT TIME ZONE 'UTC') + interval '1 day 22 hours') AT TIME ZONE 'UTC' "
        "+ make_interval(secs => ('x' || right(id::text, 8))::bit(32)::bigint % 14400) "
        "FROM tenancy.tenants WHERE status NOT IN ('erasing', 'erased') "
        "ON CONFLICT (tenant_id, kind, item_id) DO NOTHING"
    )
    op.execute("ALTER TABLE tenancy.tenants FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("DELETE FROM core.due_work WHERE kind = 'members-sync'")
