"""ingestion: demand snapshots, immutable versions of the demand history (02-data-platform §2, §3; issue #149).

- `demand_snapshots`: one per committed batch. Versions count up within a grain, and the database accepts each
  once, so two batches that commit at once cannot both build on the same version.
- `demand_snapshot_files`: the Parquet files of a snapshot. Snapshots share the files of the months that did not
  change, so a key can be on many lists.
- `batches.status` gains `committed`.

Both are tenant tables under forced RLS, and a file's key must be in its tenant's `curated/` prefix. The worker
inserts and the API reads; nobody updates or deletes. `base_id` has no foreign key: retention may remove an old
snapshot that a newer one was built on, since the newer one lists all its own files.

Revision ID: b7d3e1f0a964
Revises: 4e9b6d20c7a5
Create Date: 2026-12-12 19:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "b7d3e1f0a964"
down_revision: str | Sequence[str] | None = "4e9b6d20c7a5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("demand_snapshots", "demand_snapshot_files")
GRANTS = {"api_rt": "SELECT", "worker_rt": "SELECT, INSERT"}
STATES = "'staging', 'staged', 'validated', 'quarantined', 'failed'"
LOADED = "'staged', 'validated', 'quarantined'"


def _batch_checks(states: str, loaded: str) -> None:
    op.execute(
        f"""
        ALTER TABLE ingestion.batches
            DROP CONSTRAINT batches_status_check,
            DROP CONSTRAINT batches_raw_check,
            ADD CONSTRAINT batches_status_check CHECK (status IN ({states})),
            ADD CONSTRAINT batches_raw_check CHECK (
                (status IN ({loaded})) = (raw_prefix IS NOT NULL AND rows IS NOT NULL)
            )
        """
    )


def upgrade() -> None:
    _batch_checks(f"{STATES}, 'committed'", f"{LOADED}, 'committed'")
    op.execute(
        """
        CREATE TABLE ingestion.demand_snapshots (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            grain jsonb NOT NULL CHECK (jsonb_typeof(grain) = 'object'),
            version integer NOT NULL CHECK (version >= 1),
            batch_id uuid NOT NULL,
            base_id uuid,
            window_first date,
            window_last date,
            rows bigint NOT NULL CHECK (rows >= 0),
            rows_replaced bigint NOT NULL CHECK (rows_replaced >= 0),
            contract_version integer NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, batch_id),
            UNIQUE (tenant_id, grain, version),
            FOREIGN KEY (tenant_id, batch_id) REFERENCES ingestion.dq_reports (tenant_id, batch_id),
            CHECK ((version = 1) = (base_id IS NULL)),
            CHECK ((window_first IS NULL) = (window_last IS NULL)),
            CHECK (window_last >= window_first)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ingestion.demand_snapshot_files (
            tenant_id uuid NOT NULL,
            snapshot_id uuid NOT NULL,
            position integer NOT NULL CHECK (position >= 0),
            month date NOT NULL CHECK (extract(day FROM month) = 1),
            first_period date NOT NULL CHECK (first_period >= month),
            last_period date NOT NULL CHECK (last_period >= first_period AND last_period < month + interval '1 month'),
            object_key text NOT NULL CONSTRAINT demand_snapshot_files_object_key_check
                CHECK (starts_with(object_key, 'tenant=' || tenant_id::text || '/curated/demand_history/')),
            rows bigint NOT NULL CHECK (rows >= 1),
            bytes bigint NOT NULL CHECK (bytes >= 1),
            sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            batch_ids uuid[] NOT NULL CHECK (cardinality(batch_ids) >= 1),
            PRIMARY KEY (tenant_id, snapshot_id, position),
            UNIQUE (tenant_id, object_key, snapshot_id),
            FOREIGN KEY (tenant_id, snapshot_id) REFERENCES ingestion.demand_snapshots (tenant_id, id)
        )
        """
    )
    for table in TABLES:
        for statement in tenant_isolation_statements(table, schema="ingestion"):
            op.execute(statement)
        for role, privileges in GRANTS.items():
            op.execute(f"GRANT {privileges} ON ingestion.{table} TO {role}")


def downgrade() -> None:
    """Fails, changing nothing, while a batch is committed: the old states cannot say so."""
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE ingestion.{table}")
    _batch_checks(STATES, LOADED)
