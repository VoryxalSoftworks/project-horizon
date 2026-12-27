"""ingestion: source mappings and the signed job plans of Bridge Agents (issue #507)

- `ingestion.source_mappings`: which table of a customer's database feeds which dataset, through which agent. One active
  mapping of a tenant at most `feeds` the same dataset and grain: two would replace each other's rows.
- `ingestion.source_mapping_versions`: what each version of a mapping says. `api_rt` may update only the marks of an
  approval, so nothing changes what an agent was approved to run.
- `ingestion.agent_plans`: the plan of each agent, as the API signed it. `ingest_rt`, the gateway's role, only reads it.
- `ingestion.source_mapping_runs`: how the last run of each mapping went, as its agent reports it to the gateway.
- `ingestion.batches` says which version of a mapping a batch ran, and the window it covers.

Revision ID: b5e2c7a90d16
Revises: 9d3b6c1e8f47
Create Date: 2026-12-26 21:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.db_roles import API, INGEST
from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "b5e2c7a90d16"
down_revision: str | Sequence[str] | None = "9d3b6c1e8f47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("source_mappings", "source_mapping_versions", "agent_plans", "source_mapping_runs")

CREATE = (
    """
    CREATE TABLE ingestion.source_mappings (
        tenant_id uuid NOT NULL,
        id uuid NOT NULL,
        agent_id uuid NOT NULL,
        name text NOT NULL CHECK (length(name) BETWEEN 1 AND 128),
        dataset text NOT NULL,
        feeds text NOT NULL,
        status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'paused')),
        latest_version integer NOT NULL DEFAULT 1 CHECK (latest_version >= 1),
        approved_version integer CHECK (approved_version BETWEEN 1 AND latest_version),
        approvals integer NOT NULL DEFAULT 0 CHECK (approvals >= 0),
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id, id),
        FOREIGN KEY (tenant_id, agent_id) REFERENCES ingestion.agents (tenant_id, id),
        CHECK ((status = 'draft') = (approved_version IS NULL)),
        CHECK ((approvals = 0) = (approved_version IS NULL))
    )
    """,
    "CREATE INDEX ix_source_mappings_agent ON ingestion.source_mappings (tenant_id, agent_id)",
    """
    CREATE UNIQUE INDEX uq_source_mappings_feeds ON ingestion.source_mappings (tenant_id, feeds)
    WHERE status = 'active'
    """,
    """
    CREATE TABLE ingestion.source_mapping_versions (
        tenant_id uuid NOT NULL,
        mapping_id uuid NOT NULL,
        version integer NOT NULL CHECK (version >= 1),
        mapping jsonb NOT NULL CHECK (jsonb_typeof(mapping) = 'object'),
        sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
        created_at timestamptz NOT NULL DEFAULT now(),
        approved_at timestamptz,
        column_mapping_id uuid,
        PRIMARY KEY (tenant_id, mapping_id, version),
        FOREIGN KEY (tenant_id, mapping_id) REFERENCES ingestion.source_mappings (tenant_id, id),
        FOREIGN KEY (tenant_id, column_mapping_id) REFERENCES ingestion.column_mappings (tenant_id, id),
        CHECK ((approved_at IS NULL) = (column_mapping_id IS NULL))
    )
    """,
    """
    CREATE INDEX ix_source_mapping_versions_column_mapping
    ON ingestion.source_mapping_versions (tenant_id, column_mapping_id)
    """,
    """
    CREATE TABLE ingestion.agent_plans (
        tenant_id uuid NOT NULL,
        agent_id uuid NOT NULL,
        version bigint NOT NULL CHECK (version >= 1),
        document text NOT NULL,
        signature bytea NOT NULL,
        public_key bytea NOT NULL,
        signed_at timestamptz NOT NULL,
        PRIMARY KEY (tenant_id, agent_id),
        FOREIGN KEY (tenant_id, agent_id) REFERENCES ingestion.agents (tenant_id, id)
    )
    """,
    """
    CREATE TABLE ingestion.source_mapping_runs (
        tenant_id uuid NOT NULL,
        mapping_id uuid NOT NULL,
        version integer NOT NULL CHECK (version >= 1),
        code text NOT NULL CHECK (code ~ '^[a-z][a-z0-9_]{0,39}$'),
        database_code text CHECK (database_code ~ '^[A-Za-z0-9]{1,10}$'),
        ran_at timestamptz NOT NULL,
        read_through date,
        PRIMARY KEY (tenant_id, mapping_id),
        FOREIGN KEY (tenant_id, mapping_id) REFERENCES ingestion.source_mappings (tenant_id, id)
    )
    """,
    """
    ALTER TABLE ingestion.batches
        ADD COLUMN window_first date,
        ADD COLUMN window_last date,
        ADD FOREIGN KEY (tenant_id, source_mapping_id, source_version)
            REFERENCES ingestion.source_mapping_versions (tenant_id, mapping_id, version),
        ADD CONSTRAINT batches_source_check CHECK ((source_mapping_id IS NULL) = (source_version IS NULL)),
        ADD CONSTRAINT batches_window_check CHECK (
            (window_first IS NULL) = (window_last IS NULL)
            AND window_last >= window_first
            AND (window_first IS NULL OR source_mapping_id IS NOT NULL)
        )
    """,
)

GRANTS = (
    f"GRANT SELECT, INSERT ON ingestion.source_mappings TO {API}",
    f"GRANT UPDATE (feeds, status, latest_version, approved_version, approvals) ON ingestion.source_mappings TO {API}",
    f"GRANT SELECT, INSERT ON ingestion.source_mapping_versions TO {API}",
    f"GRANT UPDATE (approved_at, column_mapping_id) ON ingestion.source_mapping_versions TO {API}",
    f"GRANT SELECT, INSERT, UPDATE ON ingestion.agent_plans TO {API}",
    f"GRANT SELECT ON ingestion.source_mapping_runs TO {API}",
    f"GRANT SELECT ON ingestion.source_mappings TO {INGEST}",
    f"GRANT SELECT ON ingestion.source_mapping_versions TO {INGEST}",
    f"GRANT SELECT ON ingestion.agent_plans TO {INGEST}",
    f"GRANT SELECT, INSERT, UPDATE ON ingestion.source_mapping_runs TO {INGEST}",
)


def upgrade() -> None:
    # First, outside the revision's transaction, since the table has rows: an index is built without stopping writes.
    # Each step can run again, after a build that failed.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TABLE ingestion.batches "
            "ADD COLUMN IF NOT EXISTS source_mapping_id uuid, ADD COLUMN IF NOT EXISTS source_version integer"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ingestion.ix_batches_source")
        op.execute(
            "CREATE INDEX CONCURRENTLY ix_batches_source "
            "ON ingestion.batches (tenant_id, source_mapping_id, source_version) WHERE source_mapping_id IS NOT NULL"
        )
    for statement in CREATE:
        op.execute(statement)
    for table in TABLES:
        for statement in tenant_isolation_statements(table, schema="ingestion"):
            op.execute(statement)
    for statement in GRANTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE ingestion.batches
            DROP COLUMN source_mapping_id, DROP COLUMN source_version,
            DROP COLUMN window_first, DROP COLUMN window_last
        """
    )
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE ingestion.{table}")
