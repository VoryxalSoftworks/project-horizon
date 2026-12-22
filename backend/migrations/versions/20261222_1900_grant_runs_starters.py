"""What starts a workflow records its run chain (issue #287, 08-multi-tenancy-and-security §4.1).

`api_rt` and `ingest_rt`, the roles that start tenant workflows, may insert into `platform.grant_runs`, in the
tenant's context (forced RLS). They may not read, change or delete a record.

Revision ID: c7b2e5a8d104
Revises: 6e3a9c5d7f18
Create Date: 2026-12-22 19:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c7b2e5a8d104"
down_revision: str | Sequence[str] | None = "6e3a9c5d7f18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("GRANT USAGE ON SCHEMA platform TO ingest_rt")  # `api_rt` has it for the idempotency keys
    op.execute("GRANT INSERT ON platform.grant_runs TO api_rt, ingest_rt")


def downgrade() -> None:
    op.execute("REVOKE INSERT ON platform.grant_runs FROM api_rt, ingest_rt")
    op.execute("REVOKE USAGE ON SCHEMA platform FROM ingest_rt")
