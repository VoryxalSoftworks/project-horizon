"""tenancy: which tenants have their ClickHouse users (issue #608, ADR-0031).

`tenancy.clickhouse_users` has a row for each tenant whose two ClickHouse users a worker made. The provisioner, which
cannot reach ClickHouse, asks for them with a row of `core.due_work` and reads here that they are there. Only the worker
writes, so the provisioner cannot say that users exist when they do not. Tenants made in another way have no row.

It only adds.

Revision ID: 9e4a7c2f1b58
Revises: 7d2b5e9c4a16
Create Date: 2026-12-30 17:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9e4a7c2f1b58"
down_revision: str | Sequence[str] | None = "7d2b5e9c4a16"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "CREATE TABLE tenancy.clickhouse_users (tenant_id uuid PRIMARY KEY, made_at timestamptz NOT NULL DEFAULT now())"
    )
    for statement in tenant_isolation_statements("clickhouse_users", schema="tenancy"):
        op.execute(statement)
    op.execute("GRANT SELECT (tenant_id), INSERT (tenant_id) ON tenancy.clickhouse_users TO worker_rt")
    op.execute("GRANT SELECT (tenant_id) ON tenancy.clickhouse_users TO provision_rt")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TABLE tenancy.clickhouse_users")
    op.execute("DELETE FROM core.due_work WHERE kind = 'clickhouse-users'")
