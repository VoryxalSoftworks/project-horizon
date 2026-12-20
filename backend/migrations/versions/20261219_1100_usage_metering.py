"""Usage metering (issue #113, pricing-and-packaging §5, 08-multi-tenancy-and-security §9).

- `billing.subscriptions`: a tenant's plan, and a negotiated active series limit. An operator sets it
  (`admin set-plan`, which runs as the API's role).
- `billing.usage_daily`: one record per tenant, meter and UTC day. Append-only: the worker may only insert and
  read it, the API only read it, and a trigger refuses UPDATE, DELETE and TRUNCATE whoever runs them, the owner
  included. Removing the trigger is DDL, which only a reviewed migration runs.
- `billing.usage_warnings`: the warnings a month raised, one per meter, month and threshold (80 %, 100 %).
  Append-only the same way.

All three are tenant tables under forced RLS. The daily job is a `core.due_work` row of kind `daily-usage` per
tenant, which `admin create-tenant` and `admin billing-enroll` write: a migration cannot list tenants (forced RLS).

Revision ID: b7d41e9c2a65
Revises: 9e3c1a7b5d20
Create Date: 2026-12-19 11:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "b7d41e9c2a65"
down_revision: str | Sequence[str] | None = "9e3c1a7b5d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APPEND_ONLY = ("usage_daily", "usage_warnings")


def upgrade() -> None:
    op.execute("CREATE SCHEMA billing")
    op.execute(
        """
        CREATE TABLE billing.subscriptions (
            tenant_id uuid PRIMARY KEY,
            plan text NOT NULL CHECK (plan IN ('essencial', 'profissional', 'enterprise')),
            active_series_limit integer CHECK (active_series_limit > 0),
            since timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE billing.usage_daily (
            tenant_id uuid NOT NULL,
            meter text NOT NULL CHECK (meter IN ('active_series')),
            day date NOT NULL,
            quantity bigint NOT NULL CHECK (quantity >= 0),
            recorded_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, meter, day)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE billing.usage_warnings (
            tenant_id uuid NOT NULL,
            meter text NOT NULL CHECK (meter IN ('active_series')),
            month date NOT NULL CHECK (extract(day FROM month) = 1),
            threshold smallint NOT NULL CHECK (threshold IN (80, 100)),
            quantity bigint NOT NULL CHECK (quantity >= 0),
            "limit" bigint NOT NULL CHECK ("limit" > 0),
            raised_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, meter, month, threshold)
        )
        """
    )
    for table in ("subscriptions", *APPEND_ONLY):
        for statement in tenant_isolation_statements(table, schema="billing"):
            op.execute(statement)
    op.execute(
        """
        CREATE FUNCTION billing.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'billing.% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
        END
        $$
        """
    )
    for table in APPEND_ONLY:
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON billing.{table} "
            "FOR EACH ROW EXECUTE FUNCTION billing.refuse_change()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON billing.{table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION billing.refuse_change()"
        )
    op.execute("GRANT USAGE ON SCHEMA billing TO api_rt, worker_rt")
    op.execute("GRANT SELECT, INSERT, UPDATE ON billing.subscriptions TO api_rt")
    op.execute("GRANT SELECT ON billing.subscriptions TO worker_rt")
    op.execute("GRANT SELECT ON billing.usage_daily, billing.usage_warnings TO api_rt")
    op.execute("GRANT SELECT, INSERT ON billing.usage_daily, billing.usage_warnings TO worker_rt")


def downgrade() -> None:
    op.execute("DROP SCHEMA billing CASCADE")
