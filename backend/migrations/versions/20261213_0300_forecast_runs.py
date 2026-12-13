"""forecasting: forecast runs, the published pointer and the outbox (04-forecasting-engine §12.1; issue #101).

- `core.outbox`: domain events written in the transaction that causes them (02-data-platform §6). A dispatcher
  delivers them later, at least once; consumers are idempotent by `event_id`.
- `forecasting.runs`: one row per run, with its manifest (snapshot, as-of date, horizon, configuration and its
  SHA-256, code version). The manifest never changes: the worker inserts a run, then updates only its state.
  A completed run names the SHA-256 of its verified output manifest.
- `forecasting.published_runs`: the run planners see, one per tenant and scope. Only a completed run can be
  published, which the worker checks in the transaction that moves the pointer.

All three are tenant tables under forced RLS. The API reads runs and the pointer; nobody deletes. The run's
snapshot is checked through the ingestion module's interface, not by a foreign key: a module owns its tables.

Revision ID: 9f2c4a7e1b60
Revises: 55a66d58f770
Create Date: 2026-12-13 03:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "9f2c4a7e1b60"
down_revision: str | Sequence[str] | None = "55a66d58f770"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SHA256 = "'^[0-9a-f]{64}$'"
TABLES = {
    "core": {"outbox": {"worker_rt": "SELECT, INSERT"}},
    "forecasting": {
        "runs": {"api_rt": "SELECT", "worker_rt": "SELECT, INSERT, UPDATE"},
        "published_runs": {"api_rt": "SELECT", "worker_rt": "SELECT, INSERT, UPDATE"},
    },
}


def upgrade() -> None:
    for schema in TABLES:
        op.execute(f"CREATE SCHEMA {schema}")
        op.execute(f"GRANT USAGE ON SCHEMA {schema} TO api_rt, worker_rt")
    op.execute(
        """
        CREATE TABLE core.outbox (
            tenant_id uuid NOT NULL,
            event_id uuid NOT NULL,
            topic text NOT NULL CHECK (topic ~ '^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)+$'),
            payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
            created_at timestamptz NOT NULL DEFAULT now(),
            dispatched_at timestamptz CHECK (dispatched_at >= created_at),
            PRIMARY KEY (tenant_id, event_id)
        )
        """
    )
    # The dispatcher reads each tenant's pending events, oldest first, under RLS: led by the tenant, so one
    # tenant's read never walks the others' backlog.
    op.execute("CREATE INDEX outbox_pending ON core.outbox (tenant_id, created_at) WHERE dispatched_at IS NULL")
    op.execute(
        f"""
        CREATE TABLE forecasting.runs (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            scope text NOT NULL CHECK (scope ~ '^[a-z][a-z0-9_-]{{0,63}}$'),
            snapshot_id uuid NOT NULL,
            as_of date NOT NULL,
            horizon integer NOT NULL CHECK (horizon >= 1),
            configuration jsonb NOT NULL CHECK (jsonb_typeof(configuration) = 'object'),
            configuration_sha256 text NOT NULL CHECK (configuration_sha256 ~ {SHA256}),
            code_version text NOT NULL CHECK (length(code_version) BETWEEN 1 AND 128),
            status text NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'completed', 'failed', 'cancelled')),
            output_manifest_sha256 text CHECK (output_manifest_sha256 ~ {SHA256}),
            created_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz CHECK (finished_at >= created_at),
            PRIMARY KEY (tenant_id, id),
            CHECK ((status = 'completed') = (output_manifest_sha256 IS NOT NULL)),
            CHECK ((status = 'running') = (finished_at IS NULL))
        )
        """
    )
    op.execute(
        """
        CREATE TABLE forecasting.published_runs (
            tenant_id uuid NOT NULL,
            scope text NOT NULL,
            run_id uuid NOT NULL,
            published_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, scope),
            FOREIGN KEY (tenant_id, run_id) REFERENCES forecasting.runs (tenant_id, id)
        )
        """
    )
    for schema, tables in TABLES.items():
        for table, grants in tables.items():
            for statement in tenant_isolation_statements(table, schema=schema):
                op.execute(statement)
            for role, privileges in grants.items():
                op.execute(f"GRANT {privileges} ON {schema}.{table} TO {role}")


def downgrade() -> None:
    op.execute("DROP TABLE forecasting.published_runs")
    op.execute("DROP TABLE forecasting.runs")
    op.execute("DROP TABLE core.outbox")
    for schema in reversed(list(TABLES)):
        op.execute(f"DROP SCHEMA {schema}")  # fails, rather than drop it too, if anything else is in the schema
