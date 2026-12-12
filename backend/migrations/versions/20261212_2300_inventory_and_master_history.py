"""ingestion, catalog: what inventory and master data batches are committed into (02-data-platform §2.5; #216).

`inventory_snapshots` and `inventory_snapshot_files` are the shape of the demand snapshot tables (migration
b7d3e1f0a964), with the same rules: tenant tables under forced RLS, the worker inserts and the API reads, nobody
updates or deletes, and a file's key must be in its tenant's `curated/` prefix. They are separate tables because
a grain such as item × location × week is one of both datasets, and code that runs during a rollout finds the
latest demand snapshot by grain alone.

`catalog.<entity>_history` keeps every version of an item, location, customer or channel (SCD2): the whole row as
it became valid at `valid_from`, until the next one of the same entity. Tenant tables under forced RLS, append
only. The entity tables still hold the current rows. No rows are copied into the history: nothing outside tests
has written the entity tables yet.

Revision ID: 3c8a51d7e9b2
Revises: b7d3e1f0a964
Create Date: 2026-12-12 23:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "3c8a51d7e9b2"
down_revision: str | Sequence[str] | None = "b7d3e1f0a964"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("inventory_snapshots", "inventory_snapshot_files")
GRANTS = {"api_rt": "SELECT", "worker_rt": "SELECT, INSERT"}
# Each entity's code and columns, as in the catalog migration.
HISTORY = {
    "items": (
        "item_code",
        "description text NOT NULL, uom text NOT NULL, unit_cost double precision, unit_price double precision,"
        " lifecycle_status text NOT NULL, launch_date date, end_date date",
    ),
    "locations": ("location_code", "name text NOT NULL, location_type text NOT NULL, region text"),
    "customers": ("customer_code", "name text NOT NULL, segment text, region text"),
    "channels": ("channel_code", "name text NOT NULL"),
}


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE ingestion.inventory_snapshots (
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
        CREATE TABLE ingestion.inventory_snapshot_files (
            tenant_id uuid NOT NULL,
            snapshot_id uuid NOT NULL,
            position integer NOT NULL CHECK (position >= 0),
            month date NOT NULL CHECK (extract(day FROM month) = 1),
            first_period date NOT NULL CHECK (first_period >= month),
            last_period date NOT NULL CHECK (last_period >= first_period AND last_period < month + interval '1 month'),
            object_key text NOT NULL CONSTRAINT inventory_snapshot_files_object_key_check
                CHECK (starts_with(object_key, 'tenant=' || tenant_id::text || '/curated/inventory_snapshot/')),
            rows bigint NOT NULL CHECK (rows >= 1),
            bytes bigint NOT NULL CHECK (bytes >= 1),
            sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            batch_ids uuid[] NOT NULL CHECK (cardinality(batch_ids) >= 1),
            PRIMARY KEY (tenant_id, snapshot_id, position),
            UNIQUE (tenant_id, object_key, snapshot_id),
            FOREIGN KEY (tenant_id, snapshot_id) REFERENCES ingestion.inventory_snapshots (tenant_id, id)
        )
        """
    )
    for entity, (code, columns) in HISTORY.items():
        op.execute(
            f"""
            CREATE TABLE catalog.{entity}_history (
                tenant_id uuid NOT NULL,
                entity_id uuid NOT NULL,
                {code} text NOT NULL,
                {columns},
                attributes jsonb NOT NULL,
                active boolean NOT NULL,
                valid_from timestamptz NOT NULL,
                batch_id uuid,
                PRIMARY KEY (tenant_id, entity_id, valid_from),
                FOREIGN KEY (tenant_id, entity_id) REFERENCES catalog.{entity} (tenant_id, id)
            )
            """
        )
    new = [*(("ingestion", table) for table in TABLES), *(("catalog", f"{entity}_history") for entity in HISTORY)]
    for schema, table in new:
        for statement in tenant_isolation_statements(table, schema=schema):
            op.execute(statement)
        for role, privileges in GRANTS.items():
            op.execute(f"GRANT {privileges} ON {schema}.{table} TO {role}")


def downgrade() -> None:
    """Fails, changing nothing, while a batch of another dataset than demand history is committed: the previous
    code has nowhere to find what it made. A constraint is checked against every row, whatever RLS hides."""
    op.execute(
        "ALTER TABLE ingestion.batches ADD CONSTRAINT batches_downgrade_check"
        " CHECK (status <> 'committed' OR dataset = 'demand_history')"
    )
    op.execute("ALTER TABLE ingestion.batches DROP CONSTRAINT batches_downgrade_check")
    for entity in reversed(HISTORY):
        op.execute(f"DROP TABLE catalog.{entity}_history")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE ingestion.{table}")
