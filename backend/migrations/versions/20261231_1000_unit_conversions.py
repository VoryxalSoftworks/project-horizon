"""catalog and inventory: unit conversions of items, and transfer limits in one unit (issue #576).

- `catalog.unit_conversions`: every version of how much of one unit makes another, by item, loaded from a file. Rows
  are only inserted, by the worker, as those of `catalog.item_locations` are.
- `inventory.supply_network_locations` gets the unit of each of its two limits. Null, as in every limit saved before:
  the items' own units, added up. Nothing is converted.
- `inventory.unconverted_items`: the items whose quantities a calculation could not count in the unit of a limit. The
  worker adds them and deletes them with the calculation's proposals.

A downgrade stops while a limit has a unit: without it, its number would be read as the items' own units.

Revision ID: b83d5f0a2c71
Revises: 9e4a7c2f1b58
Create Date: 2026-12-31 10:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "b83d5f0a2c71"
down_revision: str | Sequence[str] | None = "9e4a7c2f1b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONVERSIONS = """
CREATE TABLE catalog.unit_conversions (
    tenant_id uuid NOT NULL,
    item_code text NOT NULL,
    from_uom text NOT NULL,
    to_uom text NOT NULL,
    valid_from timestamptz NOT NULL,
    factor double precision NOT NULL CHECK (factor BETWEEN 1e-9 AND 1e9),   -- one `from_uom` is so many `to_uom`
    active boolean NOT NULL,
    batch_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, item_code, from_uom, to_uom, valid_from)
)
"""
UNCONVERTED = """
CREATE TABLE inventory.unconverted_items (
    tenant_id uuid NOT NULL,
    calculation_id uuid NOT NULL,
    item_code text COLLATE "C" NOT NULL,
    unit text COLLATE "C" NOT NULL,     -- of a limit
    uom text,                           -- the item's own; null: nobody gave it
    PRIMARY KEY (tenant_id, calculation_id, item_code, unit),
    FOREIGN KEY (tenant_id, calculation_id) REFERENCES inventory.replenishment_calculations (tenant_id, id)
)
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(CONVERSIONS)
    op.execute(UNCONVERTED)
    for schema, name in (("catalog", "unit_conversions"), ("inventory", "unconverted_items")):
        for statement in tenant_isolation_statements(name, schema=schema):
            op.execute(statement)
    op.execute("GRANT SELECT, INSERT ON catalog.unit_conversions TO worker_rt")
    op.execute("GRANT SELECT, INSERT, DELETE ON inventory.unconverted_items TO worker_rt")
    op.execute("GRANT SELECT ON inventory.unconverted_items TO api_rt")
    op.execute(
        "ALTER TABLE inventory.supply_network_locations "
        "ADD COLUMN supply_unit text CHECK (supply_unit IS NULL OR supply_quantity IS NOT NULL), "
        "ADD COLUMN shipping_unit text CHECK (shipping_unit IS NULL OR shipping_quantity IS NOT NULL)"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(  # a constraint sees the rows of every tenant
        "ALTER TABLE inventory.supply_network_locations ADD CONSTRAINT supply_network_locations_downgrade_check "
        "CHECK (supply_unit IS NULL AND shipping_unit IS NULL)"
    )
    op.execute(
        "ALTER TABLE inventory.supply_network_locations DROP CONSTRAINT supply_network_locations_downgrade_check, "
        "DROP COLUMN shipping_unit, DROP COLUMN supply_unit"
    )
    op.execute("DROP TABLE inventory.unconverted_items")
    op.execute("DROP TABLE catalog.unit_conversions")
