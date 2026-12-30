"""inventory: the supply network, and transfers between its locations (issue #127).

- `inventory.supply_networks` and `inventory.supply_network_locations`: every version of which location supplies which,
  with its limits. Rows are only inserted.
- `inventory.recommendations` gets the kind of a suggestion. A transfer has the location it comes from, what was asked
  for, and what cut it. The indexes of its lists have the kind.
- `inventory.purchase_releases` gets the kind of its lines: a release has transfers or purchases, and the foreign key
  of its lines says so.
- `inventory.replenishment_calculations` gets the version of the network it used and how many transfers it proposes.
- `catalog.item_locations` gets the optional source of an item at a location.

What exists is of the kind `purchase`, which is the default, so the code before this revision goes on. Suggestions are
many: their indexes are built, and their constraints checked, without stopping reads or writes. Each of those steps can
run again after one that failed. A downgrade stops while there is a transfer or a release of transfers: without their
kind they would be read as purchases.

Revision ID: 5f1c8e3a9d27
Revises: 9e4b7d1c6a25
Create Date: 2026-12-30 10:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5f1c8e3a9d27"
down_revision: str | Sequence[str] | None = "9e4b7d1c6a25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NETWORKS = """
CREATE TABLE inventory.supply_networks (
    tenant_id uuid NOT NULL,
    version integer NOT NULL CHECK (version >= 1),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    created_by text NOT NULL,
    locations integer NOT NULL CHECK (locations >= 0),
    PRIMARY KEY (tenant_id, version)
)
"""
LOCATIONS = """
CREATE TABLE inventory.supply_network_locations (
    tenant_id uuid NOT NULL,
    version integer NOT NULL,
    location_code text COLLATE "C" NOT NULL,
    source_location_code text COLLATE "C",     -- null: it buys from suppliers
    supply_quantity double precision CHECK (supply_quantity > 0),       -- the most it gets from its source
    supply_days smallint CHECK (supply_days BETWEEN 1 AND 28),          -- in so many days
    shipping_quantity double precision CHECK (shipping_quantity > 0),   -- the most it sends to all the others
    shipping_days smallint CHECK (shipping_days BETWEEN 1 AND 28),
    sells_directly boolean NOT NULL,           -- false: its demand in a plan is what it sends
    PRIMARY KEY (tenant_id, version, location_code),
    FOREIGN KEY (tenant_id, version) REFERENCES inventory.supply_networks (tenant_id, version),
    FOREIGN KEY (tenant_id, version, source_location_code)
        REFERENCES inventory.supply_network_locations (tenant_id, version, location_code),
    CHECK (source_location_code <> location_code),
    CHECK ((supply_quantity IS NULL) = (supply_days IS NULL)),
    CHECK ((shipping_quantity IS NULL) = (shipping_days IS NULL)),
    CHECK (supply_quantity IS NULL OR source_location_code IS NOT NULL)
)
"""
LISTS = {  # an index of `inventory.recommendations`: the one it replaces, its columns after the tenant, its condition
    "recommendations_proposed_by_kind": (
        "recommendations_proposed",
        "calculation_id, {}urgency, item_code, location_code, id",
        "state = 'proposed'",
    ),
    "recommendations_decided_by_kind": (
        "recommendations_decided",
        "state, {}urgency, item_code, location_code, id",
        "state <> 'proposed'",
    ),
}
CONSTRAINTS = {
    "recommendations_kind_check": "CHECK (kind IN ('purchase', 'transfer'))",
    "recommendations_limited_by_check": ("CHECK (limited_by IN ('source_stock', 'source_capacity', 'route_capacity'))"),
    "recommendations_transfer_check": (
        "CHECK ((kind = 'transfer') = (source_location_code IS NOT NULL) "
        "AND (kind = 'transfer') = (requested_quantity IS NOT NULL) AND (kind = 'transfer' OR limited_by IS NULL))"
    ),
    # What is above it was given to another location, or is over a limit.
    "recommendations_transfer_quantity_check": (
        "CHECK (kind = 'purchase' OR (quantity <= suggested_quantity AND suggested_quantity <= requested_quantity))"
    ),
    "recommendations_release_fkey": (
        "FOREIGN KEY (tenant_id, release_id, kind) REFERENCES inventory.purchase_releases (tenant_id, id, kind)"
    ),
}


def _index(name: str, columns: str, condition: str) -> None:
    op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS inventory.{name}")  # one whose build failed is there, and invalid
    op.execute(
        f"CREATE INDEX CONCURRENTLY {name} ON inventory.recommendations (tenant_id, {columns}) WHERE {condition}"
    )


def _suggestions() -> None:
    """Outside the revision's transaction, since the table has rows. Each step can run again after one that failed."""
    table = "inventory.recommendations"
    op.execute("SET lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE inventory.purchase_releases ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'purchase' "
        "CHECK (kind IN ('purchase', 'transfer'))"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS purchase_releases_kind_key ON inventory.purchase_releases "
        "(tenant_id, id, kind)"
    )
    op.execute(
        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'purchase', "
        'ADD COLUMN IF NOT EXISTS source_location_code text COLLATE "C", '
        "ADD COLUMN IF NOT EXISTS requested_quantity double precision, ADD COLUMN IF NOT EXISTS limited_by text"
    )
    for name, rule in CONSTRAINTS.items():
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {rule} NOT VALID")  # of new rows from now on
        op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")  # and of the others, without a long lock
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS recommendations_tenant_id_release_id_fkey")
    for name, (old, columns, condition) in LISTS.items():
        _index(name, columns.format("kind, "), condition)
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS inventory.{old}")
    op.execute("RESET lock_timeout")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _suggestions()
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE catalog.item_locations ADD COLUMN source_location_code text")
    op.execute(NETWORKS)
    op.execute(LOCATIONS)
    for name in ("supply_networks", "supply_network_locations"):
        for statement in tenant_isolation_statements(name, schema="inventory"):
            op.execute(statement)
        op.execute(f"GRANT SELECT ON inventory.{name} TO api_rt, worker_rt")
    op.execute("GRANT INSERT (tenant_id, version, created_by, locations) ON inventory.supply_networks TO api_rt")
    op.execute("GRANT INSERT ON inventory.supply_network_locations TO api_rt")
    op.execute(
        "GRANT SELECT (tenant_id, version, created_by, created_at) ON inventory.supply_networks TO subject_rt"
    )  # who made it and when, for a data subject request (ADR-0027)
    op.execute(
        "ALTER TABLE inventory.replenishment_calculations "
        "ADD COLUMN network_version integer, "  # null: without a network
        "ADD COLUMN transfers integer NOT NULL DEFAULT 0 CHECK (transfers >= 0)"
    )
    op.execute("GRANT UPDATE (network_version, transfers) ON inventory.replenishment_calculations TO worker_rt")
    op.execute("GRANT INSERT (kind) ON inventory.purchase_releases TO api_rt")


def downgrade() -> None:
    """The network and the item exceptions go. It stops while there is a transfer."""
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in ("recommendations", "purchase_releases"):  # a constraint sees the rows of every tenant
        op.execute(f"ALTER TABLE inventory.{table} ADD CONSTRAINT {table}_downgrade_check CHECK (kind = 'purchase')")
    op.execute(
        "ALTER TABLE inventory.recommendations ADD CONSTRAINT recommendations_tenant_id_release_id_fkey "
        "FOREIGN KEY (tenant_id, release_id) REFERENCES inventory.purchase_releases (tenant_id, id)"
    )
    for name, (old, columns, condition) in LISTS.items():
        op.execute(f"DROP INDEX inventory.{name}")
        op.execute(
            f"CREATE INDEX {old} ON inventory.recommendations (tenant_id, {columns.format('')}) WHERE {condition}"
        )
    op.execute(
        "ALTER TABLE inventory.recommendations "
        + ", ".join(f"DROP CONSTRAINT {name}" for name in ("recommendations_downgrade_check", *CONSTRAINTS))
        + ", DROP COLUMN limited_by, DROP COLUMN requested_quantity, DROP COLUMN source_location_code, DROP COLUMN kind"
    )
    op.execute(
        "ALTER TABLE inventory.purchase_releases DROP CONSTRAINT purchase_releases_downgrade_check, DROP COLUMN kind"
    )
    op.execute("ALTER TABLE inventory.replenishment_calculations DROP COLUMN transfers, DROP COLUMN network_version")
    op.execute("DROP TABLE inventory.supply_network_locations")
    op.execute("DROP TABLE inventory.supply_networks")
    op.execute("ALTER TABLE catalog.item_locations DROP COLUMN source_location_code")
