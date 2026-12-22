"""The worker purges expired idempotency keys (issue #186, 09-api-design §3.4).

The purge runs on a worker, as `worker_rt`, in each tenant's context (forced RLS): it reads expired keys and
deletes them, nothing else. Its schedule is a row of `core.due_work` per tenant, written with the tenant's first
key (`horizon.core.http.idempotency`).

Revision ID: 4b8e2d6f1a93
Revises: 5d1b7e9c3a42
Create Date: 2026-12-16 03:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4b8e2d6f1a93"
down_revision: str | Sequence[str] | None = "5d1b7e9c3a42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("GRANT USAGE ON SCHEMA platform TO worker_rt")
    op.execute("GRANT SELECT, DELETE ON platform.idempotency_keys TO worker_rt")


def downgrade() -> None:
    op.execute("REVOKE SELECT, DELETE ON platform.idempotency_keys FROM worker_rt")
    op.execute("REVOKE USAGE ON SCHEMA platform FROM worker_rt")
