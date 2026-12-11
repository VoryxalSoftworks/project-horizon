"""catalog: master data and versioned hierarchies (01-domain-model §2.1, §5; canonical contracts v1).

Every table is a tenant table: forced RLS, a key led by `tenant_id`, and foreign keys that include
`tenant_id`, so no row can point at another tenant's row (foreign key checks bypass RLS).

A hierarchy version is immutable: its levels, nodes and leaves are only inserted, and a reclassification is
a new version. Entities are upserted and never deleted.
The worker (ingestion commits) writes; the API only reads until the master data API grants itself more.

Revision ID: 8c4e1a7d2b90
Revises: 3f6b2c1d9e47
Create Date: 2026-12-11 13:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "8c4e1a7d2b90"
down_revision: str | Sequence[str] | None = "3f6b2c1d9e47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CODE = "text NOT NULL CHECK (char_length({0}) BETWEEN 1 AND 64 AND {0} = btrim({0}))"
ATTRIBUTES = "attributes jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(attributes) = 'object')"
AUDIT = "created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()"
ENTITIES = ("items", "locations", "customers", "channels")
HIERARCHY_TABLES = ("hierarchies", "hierarchy_versions", "hierarchy_levels", "hierarchy_nodes", "hierarchy_leaves")


def _entity(table: str, code: str, columns: str) -> str:
    return f"""
        CREATE TABLE catalog.{table} (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            {code} {CODE.format(code)},
            {columns},
            {ATTRIBUTES},
            active boolean NOT NULL DEFAULT true,
            {AUDIT},
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, {code})
        )
    """


def upgrade() -> None:
    op.execute("CREATE SCHEMA catalog")
    op.execute("GRANT USAGE ON SCHEMA catalog TO api_rt, worker_rt")
    op.execute(
        _entity(
            "items",
            "item_code",
            f"""description text NOT NULL,
            uom {CODE.format("uom")},
            unit_cost double precision CHECK (unit_cost >= 0),
            unit_price double precision CHECK (unit_price >= 0),
            lifecycle_status text NOT NULL CHECK (lifecycle_status IN ('active', 'discontinued')),
            launch_date date,
            end_date date,
            CHECK (end_date >= launch_date)""",
        )
    )
    op.execute(
        _entity(
            "locations",
            "location_code",
            """name text NOT NULL,
            location_type text NOT NULL CHECK (location_type IN ('plant', 'dc', 'store', 'virtual')),
            region text""",
        )
    )
    op.execute(_entity("customers", "customer_code", "name text NOT NULL, segment text, region text"))
    op.execute(_entity("channels", "channel_code", "name text NOT NULL"))

    op.execute(
        """
        CREATE TABLE catalog.hierarchies (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            dimension text NOT NULL CHECK (dimension IN ('product', 'location', 'customer', 'channel')),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, dimension)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.hierarchy_versions (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            hierarchy_id uuid NOT NULL,
            version integer NOT NULL CHECK (version >= 1),
            content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, hierarchy_id, version),
            FOREIGN KEY (tenant_id, hierarchy_id) REFERENCES catalog.hierarchies (tenant_id, id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE catalog.hierarchy_levels (
            tenant_id uuid NOT NULL,
            version_id uuid NOT NULL,
            level smallint NOT NULL CHECK (level BETWEEN 1 AND 8),
            name text NOT NULL CHECK (name <> ''),
            PRIMARY KEY (tenant_id, version_id, level),
            FOREIGN KEY (tenant_id, version_id) REFERENCES catalog.hierarchy_versions (tenant_id, id)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE catalog.hierarchy_nodes (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            version_id uuid NOT NULL,
            level smallint NOT NULL CHECK (level BETWEEN 2 AND 8),
            node_code {CODE.format("node_code")},
            name text NOT NULL,
            parent_id uuid,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, version_id, node_code),
            UNIQUE (tenant_id, version_id, id),
            FOREIGN KEY (tenant_id, version_id) REFERENCES catalog.hierarchy_versions (tenant_id, id)
            -- No per-row keys from parent_id or level within the version: the loader checks the whole tree first
            -- (catalog domain check_hierarchy) and maps the ids it generates in the same transaction. On rows
            -- filled in that transaction, the planner has no statistics and each key lookup scans the table.
        )
        """
    )
    op.execute("CREATE INDEX ix_hierarchy_nodes_parent ON catalog.hierarchy_nodes (tenant_id, version_id, parent_id)")
    op.execute(
        f"""
        CREATE TABLE catalog.hierarchy_leaves (
            tenant_id uuid NOT NULL,
            version_id uuid NOT NULL,
            member_code {CODE.format("member_code")},
            node_id uuid NOT NULL,
            PRIMARY KEY (tenant_id, version_id, member_code),
            FOREIGN KEY (tenant_id, version_id) REFERENCES catalog.hierarchy_versions (tenant_id, id)
            -- No per-row key from node_id to hierarchy_nodes, for the reason given on that table.
        )
        """
    )
    op.execute("CREATE INDEX ix_hierarchy_leaves_node ON catalog.hierarchy_leaves (tenant_id, version_id, node_id)")

    for table in (*ENTITIES, *HIERARCHY_TABLES):
        for statement in tenant_isolation_statements(table, schema="catalog"):
            op.execute(statement)
    for table in ENTITIES:
        op.execute(f"GRANT SELECT ON catalog.{table} TO api_rt")
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON catalog.{table} TO worker_rt")
    for table in HIERARCHY_TABLES:
        op.execute(f"GRANT SELECT ON catalog.{table} TO api_rt")
        op.execute(f"GRANT SELECT, INSERT ON catalog.{table} TO worker_rt")  # versions are immutable


def downgrade() -> None:
    for table in reversed((*ENTITIES, *HIERARCHY_TABLES)):
        op.execute(f"DROP TABLE catalog.{table}")
    op.execute("DROP SCHEMA catalog")  # fails, rather than drop it too, if anything else is in the schema
