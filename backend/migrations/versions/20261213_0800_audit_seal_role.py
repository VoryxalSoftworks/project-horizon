"""audit: the audit worker's reads, for sealing and checking the log's days (08 §10; issue #213).

`audit_rt` reads `audit.events`, one tenant at a time under forced RLS. A tenant's first day is the day of its
first event (`tenant.created`). The digests go to the locked audit bucket. The one thing it writes in PostgreSQL is
which run chain a tenant grant drives (`platform.grant_runs`), as every worker does before its first activity.
The grant is on the parent table only, like the other runtimes', so a partition cannot be reached directly.

Revision ID: 7d3c1a9e5b82
Revises: a4d9c2e7f315
Create Date: 2026-12-13 08:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "7d3c1a9e5b82"
down_revision: str | Sequence[str] | None = "a4d9c2e7f315"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("GRANT USAGE ON SCHEMA audit TO audit_rt")
    op.execute("GRANT SELECT ON audit.events TO audit_rt")
    op.execute("GRANT USAGE ON SCHEMA platform TO audit_rt")
    op.execute("GRANT SELECT, INSERT ON platform.grant_runs TO audit_rt")


def downgrade() -> None:
    op.execute("REVOKE SELECT, INSERT ON platform.grant_runs FROM audit_rt")
    op.execute("REVOKE USAGE ON SCHEMA platform FROM audit_rt")
    op.execute("REVOKE SELECT ON audit.events FROM audit_rt")
    op.execute("REVOKE USAGE ON SCHEMA audit FROM audit_rt")
