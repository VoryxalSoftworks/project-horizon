"""platform: the internal admin console's database role reads the directory of tenants (issue #114, ADR-0031).

- `console_rt` reads who the tenants are, their plans and their usage counts, and changes plans. It has no grant on a
  table with business data.
- `console_directory` lets that role, and no other, read every row of `tenancy.tenants`: the one policy that shows a
  role more than the bound tenant. It is for SELECT only; everything else the console reads or writes stays under
  `tenant_isolation`, one tenant at a time.
- `audit.events.actor_type` accepts `platform_admin`. Code from before this revision cannot read such an event, so
  after the first one a rollback breaks `GET /v1/audit-events` for its tenant.

Revision ID: a7e2c4d81f39
Revises: 6f2b9d4e8a13
Create Date: 2026-12-29 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a7e2c4d81f39"
down_revision: str | Sequence[str] | None = "6f2b9d4e8a13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTORS = ("user", "system", "operator", "agent", "api_key")


def _actor_types(*types: str, checked: str = "") -> None:
    allowed = ", ".join(f"'{name}'" for name in types)
    op.execute(
        f"""
        ALTER TABLE audit.events
            DROP CONSTRAINT events_actor_type_check,
            ADD CONSTRAINT events_actor_type_check CHECK (actor_type IN ({allowed})){checked}
        """
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("GRANT USAGE ON SCHEMA tenancy, billing, audit TO console_rt")
    # Columns, not the table: one added later is not shown to the console by itself.
    op.execute("GRANT SELECT (id, slug, name, status, created_at) ON tenancy.tenants TO console_rt")
    op.execute("CREATE POLICY console_directory ON tenancy.tenants FOR SELECT TO console_rt USING (true)")
    op.execute("GRANT SELECT, INSERT, UPDATE ON billing.subscriptions TO console_rt")
    op.execute("GRANT SELECT ON billing.usage_daily, billing.usage_warnings TO console_rt")
    op.execute("GRANT INSERT ON audit.events TO console_rt")
    _actor_types(*ACTORS, "platform_admin")


def downgrade() -> None:
    # The log is append-only: events of platform admins stay, and the old check holds for new rows only.
    _actor_types(*ACTORS, checked=" NOT VALID")
    op.execute("REVOKE INSERT ON audit.events FROM console_rt")
    op.execute("REVOKE SELECT ON billing.usage_daily, billing.usage_warnings FROM console_rt")
    op.execute("REVOKE SELECT, INSERT, UPDATE ON billing.subscriptions FROM console_rt")
    op.execute("DROP POLICY console_directory ON tenancy.tenants")
    op.execute("REVOKE SELECT (id, slug, name, status, created_at) ON tenancy.tenants FROM console_rt")
    op.execute("REVOKE USAGE ON SCHEMA tenancy, billing, audit FROM console_rt")
