"""ingestion: Bridge Agents and the gateway's runtime role (#103, ADR-0014).

- `ingestion.agents`: one row per Bridge Agent of a tenant, with the SHA-256 of its current client certificate.
  The ingestion gateway reads it on every request (a revoked agent, or a replaced certificate, acts for nobody)
  and records `last_seen_at` and the agent's version. A tenant table under forced RLS.
- `ingest_rt`, the gateway's role, created by the role bootstrap like `api_rt` and `worker_rt`: agents, the
  uploads and batches it hands to ingestion, the mappings it reads, audit events, and the ids of the snapshots
  a batch made. Nothing else.
- `audit.events.actor_type` accepts `agent`: what an agent does is recorded under its id.

Revision ID: 5e7a3c9d2b81
Revises: 8f2d4b6a1c93
Create Date: 2026-12-19 10:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5e7a3c9d2b81"
down_revision: str | Sequence[str] | None = "8f2d4b6a1c93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INGEST_GRANTS = {
    "ingestion.agents": "SELECT, INSERT, UPDATE",
    "ingestion.uploads": "SELECT, INSERT",
    "ingestion.batches": "SELECT, INSERT",
    "ingestion.column_mappings": "SELECT",
    "audit.events": "INSERT",
    # A batch names the snapshot it made (`Batch.snapshot_id`): the ids only, none of the snapshot's facts.
    "ingestion.demand_snapshots": "SELECT (tenant_id, id, batch_id)",
    "ingestion.inventory_snapshots": "SELECT (tenant_id, id, batch_id)",
}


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
    op.execute(
        """
        CREATE TABLE ingestion.agents (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 128),
            certificate_sha256 text NOT NULL CHECK (certificate_sha256 ~ '^[0-9a-f]{64}$'),
            status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
            version text CHECK (char_length(version) BETWEEN 1 AND 64),
            created_at timestamptz NOT NULL DEFAULT now(),
            last_seen_at timestamptz,
            revoked_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, certificate_sha256),
            CHECK ((status = 'revoked') = (revoked_at IS NOT NULL))
        )
        """
    )
    for statement in tenant_isolation_statements("agents", schema="ingestion"):
        op.execute(statement)
    op.execute("GRANT USAGE ON SCHEMA ingestion, audit TO ingest_rt")
    for table, privileges in INGEST_GRANTS.items():
        op.execute(f"GRANT {privileges} ON {table} TO ingest_rt")
    _actor_types("user", "system", "operator", "agent")


def downgrade() -> None:
    # The log is append-only: events of agents stay, and the old check holds for new rows only.
    _actor_types("user", "system", "operator", checked=" NOT VALID")
    for table in INGEST_GRANTS:
        op.execute(f"REVOKE ALL ON {table} FROM ingest_rt")
    op.execute("REVOKE USAGE ON SCHEMA ingestion, audit FROM ingest_rt")
    op.execute("DROP TABLE ingestion.agents")
