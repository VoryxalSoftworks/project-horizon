"""inventory: the supply network, and transfers between its locations (issue #127).

- `inventory.supply_networks` and `inventory.supply_network_locations`: every version of which location supplies which,
  with its limits. Rows are only inserted.
- `inventory.recommendations` gets the kind of a suggestion. A transfer has the location it comes from, what was asked
  for, and what cut it. The two indexes of its lists start with the kind.
- `inventory.purchase_releases` gets the kind of its lines: a release has transfers or purchases, and the foreign key
  of its lines says so.
- `inventory.replenishment_calculations` gets the version of the network it used and how many transfers it proposes.
- `catalog.item_locations` gets the optional source of an item at a location.

What exists is of the kind `purchase`, which is the default, so the code before this revision goes on. A downgrade
deletes the transfers, whose release would otherwise be read as one of purchases, and with them their files' records.

Revision ID: 5f1c8e3a9d27
Revises: 4e9a7c2d5b81
Create Date: 2026-12-29 12:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5f1c8e3a9d27"
down_revision: str | Sequence[str] | None = "4e9a7c2d5b81"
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
LISTS = {  # an index of `inventory.recommendations`: its columns after the tenant, and its condition
    "recommendations_proposed": ("calculation_id, {}urgency, item_code, location_code, id", "state = 'proposed'"),
    "recommendations_decided": ("state, {}urgency, item_code, location_code, id", "state <> 'proposed'"),
}


def _lists(kind: str) -> None:
    for name, (columns, condition) in LISTS.items():
        op.execute(f"DROP INDEX inventory.{name}")
        op.execute(
            f"CREATE INDEX {name} ON inventory.recommendations (tenant_id, {columns.format(kind)}) WHERE {condition}"
        )


def upgrade() -> None:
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
    op.execute(
        "ALTER TABLE inventory.purchase_releases "
        "ADD COLUMN kind text NOT NULL DEFAULT 'purchase' CHECK (kind IN ('purchase', 'transfer')), "
        "ADD CONSTRAINT purchase_releases_kind_key UNIQUE (tenant_id, id, kind)"
    )
    op.execute("GRANT INSERT (kind) ON inventory.purchase_releases TO api_rt")
    op.execute(
        """
        ALTER TABLE inventory.recommendations
            ADD COLUMN kind text NOT NULL DEFAULT 'purchase' CHECK (kind IN ('purchase', 'transfer')),
            ADD COLUMN source_location_code text COLLATE "C",
            ADD COLUMN requested_quantity double precision,
            ADD COLUMN limited_by text CHECK (limited_by IN ('source_stock', 'source_capacity', 'route_capacity')),
            ADD CONSTRAINT recommendations_transfer_check CHECK (
                (kind = 'transfer') = (source_location_code IS NOT NULL)
                AND (kind = 'transfer') = (requested_quantity IS NOT NULL)
                AND (kind = 'transfer' OR limited_by IS NULL)
            ),
            -- What is above it was given to another location, or is over a limit.
            ADD CONSTRAINT recommendations_transfer_quantity_check CHECK (
                kind = 'purchase' OR (quantity <= suggested_quantity AND suggested_quantity <= requested_quantity)
            ),
            DROP CONSTRAINT recommendations_tenant_id_release_id_fkey,
            ADD CONSTRAINT recommendations_release_fkey FOREIGN KEY (tenant_id, release_id, kind)
                REFERENCES inventory.purchase_releases (tenant_id, id, kind)
        """
    )
    _lists("kind, ")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "DELETE FROM forecasting.exports e USING inventory.purchase_releases r "
        "WHERE r.tenant_id = e.tenant_id AND r.id = e.release_id AND r.kind = 'transfer'"
    )
    op.execute("DELETE FROM inventory.recommendations WHERE kind = 'transfer'")
    op.execute("DELETE FROM inventory.purchase_releases WHERE kind = 'transfer'")
    _lists("")
    op.execute(
        """
        ALTER TABLE inventory.recommendations
            DROP CONSTRAINT recommendations_release_fkey,
            ADD CONSTRAINT recommendations_tenant_id_release_id_fkey FOREIGN KEY (tenant_id, release_id)
                REFERENCES inventory.purchase_releases (tenant_id, id),
            DROP COLUMN limited_by, DROP COLUMN requested_quantity, DROP COLUMN source_location_code, DROP COLUMN kind
        """
    )
    op.execute("ALTER TABLE inventory.purchase_releases DROP COLUMN kind")
    op.execute("ALTER TABLE inventory.replenishment_calculations DROP COLUMN transfers, DROP COLUMN network_version")
    op.execute("DROP TABLE inventory.supply_network_locations")
    op.execute("DROP TABLE inventory.supply_networks")
    op.execute("ALTER TABLE catalog.item_locations DROP COLUMN source_location_code")
