"""ingestion: data quality against what the tenant has, and data readiness (02-data-platform §2.2, §2.5; issue #211).

- `dq_settings`: a tenant's choices for the rules; no row means the defaults. The API writes it.
- `dq_batch_profiles`: what later batches are compared with, one per checked batch. The worker writes it once.
- `dq_readiness`: the numbers behind the readiness score, one per demand snapshot. The worker writes it once
  and the API reads it.

All are tenant tables: forced RLS, keys led by `tenant_id`, and foreign keys that include it.

Revision ID: 2a7c5e9d1f48
Revises: b7d3e1f0a964
Create Date: 2026-12-13 01:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "2a7c5e9d1f48"
down_revision: str | Sequence[str] | None = "b7d3e1f0a964"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GRANTS = {
    "dq_settings": {"api_rt": "SELECT, INSERT, UPDATE", "worker_rt": "SELECT"},
    "dq_batch_profiles": {"worker_rt": "SELECT, INSERT"},
    "dq_readiness": {"api_rt": "SELECT", "worker_rt": "SELECT, INSERT"},
}


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE ingestion.dq_settings (
            tenant_id uuid NOT NULL PRIMARY KEY,
            referential_integrity text NOT NULL CHECK (referential_integrity IN ('warning', 'blocking')),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ingestion.dq_batch_profiles (
            tenant_id uuid NOT NULL,
            batch_id uuid NOT NULL,
            dataset text NOT NULL,
            grain jsonb CHECK (jsonb_typeof(grain) = 'object'),
            rows bigint NOT NULL CHECK (rows >= 0),
            first_period date,
            last_period date CHECK (last_period >= first_period),
            period_totals jsonb NOT NULL CHECK (jsonb_typeof(period_totals) = 'object'),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, batch_id),
            FOREIGN KEY (tenant_id, batch_id) REFERENCES ingestion.batches (tenant_id, id)
        )
        """
    )
    op.execute("CREATE INDEX ix_dq_batch_profiles_dataset ON ingestion.dq_batch_profiles (tenant_id, dataset)")
    op.execute(
        """
        CREATE TABLE ingestion.dq_readiness (
            tenant_id uuid NOT NULL,
            snapshot_id uuid NOT NULL,
            first_period date,
            last_period date CHECK (last_period >= first_period),
            series bigint NOT NULL CHECK (series >= 0),
            periods bigint NOT NULL CHECK (periods >= 0),
            missing bigint NOT NULL CHECK (missing BETWEEN 0 AND periods),
            items_with_history bigint NOT NULL CHECK (items_with_history BETWEEN 0 AND active_items),
            active_items bigint NOT NULL CHECK (active_items >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, snapshot_id),
            FOREIGN KEY (tenant_id, snapshot_id) REFERENCES ingestion.demand_snapshots (tenant_id, id)
        )
        """
    )
    for table, grants in GRANTS.items():
        for statement in tenant_isolation_statements(table, schema="ingestion"):
            op.execute(statement)
        for role, privileges in grants.items():
            op.execute(f"GRANT {privileges} ON ingestion.{table} TO {role}")


def downgrade() -> None:
    for table in reversed(GRANTS):
        op.execute(f"DROP TABLE ingestion.{table}")
