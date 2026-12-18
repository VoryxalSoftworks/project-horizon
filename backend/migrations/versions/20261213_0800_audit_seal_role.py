"""audit: the audit worker's reads, for sealing and checking the log's days (08 §10; issue #213).

`audit_rt` reads `audit.events`, one tenant at a time under forced RLS. A tenant's first day is the day of its
first event (`tenant.created`). It writes nothing in PostgreSQL: the digests go to the locked audit bucket.
The grant is on the parent table only, like the other runtimes', so a partition cannot be reached directly.

Revision ID: 7d3c1a9e5b82
Revises: c3a9d5e7f214
Create Date: 2026-12-13 08:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "7d3c1a9e5b82"
down_revision: str | Sequence[str] | None = "c3a9d5e7f214"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("GRANT USAGE ON SCHEMA audit TO audit_rt")
    op.execute("GRANT SELECT ON audit.events TO audit_rt")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON audit.events FROM audit_rt")
    op.execute("REVOKE USAGE ON SCHEMA audit FROM audit_rt")
