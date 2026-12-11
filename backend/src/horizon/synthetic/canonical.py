"""Tables in the canonical upload format (01-domain-model §2 and §4.1).

Provisional until the canonical data model work item fixes the format; the generator then follows it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from horizon.synthetic.demand import CENSORED, INACTIVE, MISSING, Block
from horizon.synthetic.hierarchies import CHANNELS, LEVELS, MasterData
from horizon.synthetic.inventory import Inventory
from horizon.synthetic.periods import Calendar

# One row of demand_history is one period of one series at this grain.
GRAIN = ("period_start", "item_code", "location_code", "customer_code", "channel_code", "demand_type")
DEMAND_TYPE = "invoice"


def typed_schema(fields: list[pa.Field[Any]]) -> pa.Schema:
    return pa.schema(fields)


DEMAND_SCHEMA = typed_schema(
    [
        pa.field("period_start", pa.date32()),
        pa.field("item_code", pa.string()),
        pa.field("location_code", pa.string()),
        pa.field("customer_code", pa.string()),
        pa.field("channel_code", pa.string()),
        pa.field("demand_type", pa.string()),
        pa.field("quantity", pa.int64()),
        pa.field("value", pa.float64()),
        pa.field("observation_state", pa.string()),
    ]
)


# One row of inventory_snapshot is the opening balance of an item at a location in one period.
INVENTORY_GRAIN = ("snapshot_date", "item_code", "location_code")
INVENTORY_SCHEMA = typed_schema(
    [
        pa.field("snapshot_date", pa.date32()),
        pa.field("item_code", pa.string()),
        pa.field("location_code", pa.string()),
        pa.field("on_hand", pa.int64()),
        pa.field("in_transit", pa.int64()),
        pa.field("allocated", pa.int64()),
        pa.field("blocked", pa.int64()),
    ]
)


def master_tables(master: MasterData, calendar: Calendar) -> dict[str, pa.Table]:
    items = master.items
    periods = len(calendar.starts)
    launch = [calendar.starts[i] if i > 0 else None for i in items.launch_index]
    end = [calendar.starts[i] - timedelta(days=1) if i < periods else None for i in items.end_index]
    nodes = master.nodes
    return {
        "items": pa.table(
            {
                "item_code": items.codes,
                "description": items.descriptions,
                "uom": items.uoms,
                "unit_price": items.unit_price,
                "unit_cost": items.unit_cost,
                "lifecycle_status": ["discontinued" if e is not None else "active" for e in end],
                "launch_date": pa.array(launch, pa.date32()),
                "end_date": pa.array(end, pa.date32()),
                "product_line_code": items.parent_codes,
            }
        ),
        "locations": pa.table(
            {
                "location_code": master.locations.codes,
                "name": master.locations.names,
                "location_type": master.locations.types,
                "city_code": master.locations.parent_codes,
            }
        ),
        "customers": pa.table(
            {
                "customer_code": master.customers.codes,
                "name": master.customers.names,
                "customer_group_code": master.customers.parent_codes,
            }
        ),
        "channels": pa.table(
            {
                "channel_code": [c[0] for c in CHANNELS],
                "name": [c[1] for c in CHANNELS],
                "channel_type_code": [c[2] for c in CHANNELS],
            }
        ),
        "hierarchy_levels": pa.table(
            {
                "hierarchy": [h for h, levels in LEVELS.items() for _ in levels],
                "level": pa.array([n for levels in LEVELS.values() for n in range(1, len(levels) + 1)], pa.int64()),
                "level_name": [name for levels in LEVELS.values() for name in levels],
            }
        ),
        "hierarchy_nodes": pa.table(
            {
                "hierarchy": [n.hierarchy for n in nodes],
                "level": pa.array([n.level for n in nodes], pa.int64()),
                "level_name": [n.level_name for n in nodes],
                "node_code": [n.code for n in nodes],
                "node_name": [n.name for n in nodes],
                "parent_code": pa.array([n.parent_code for n in nodes], pa.string()),
            }
        ),
    }


def series_keys(block: Block, master: MasterData) -> dict[str, npt.NDArray[np.object_]]:
    """Codes of each series in the block, one entry per series."""
    rows = slice(block.first_series, block.first_series + block.size)
    return {
        "item_code": master.item_codes[master.series_item[rows]],
        "location_code": master.location_codes[master.series_location[rows]],
        "customer_code": master.customer_codes[master.series_customer[rows]],
        "channel_code": master.channel_codes[master.series_channel[rows]],
    }


def demand_table(block: Block, master: MasterData, calendar: Calendar) -> pa.Table:
    """Rows for every period the source recorded: observed (recorded zeros included) or censored.

    A missing period has no row (01-domain-model §4.1); the truth file says which periods are missing.
    """
    keep = ~np.isin(block.state, (INACTIVE, MISSING)).ravel()
    state = block.state.ravel()[keep]
    quantity = block.recorded.ravel()[keep]
    price = master.items.unit_price[master.series_item[block.first_series : block.first_series + block.size]]
    value = np.round(block.recorded * price[:, None], 2).ravel()[keep]
    periods = len(calendar.starts)
    labels = np.where(state == CENSORED, "censored", "observed")
    columns: dict[str, pa.Array[Any]] = {
        "period_start": pa.array(np.tile(np.array(calendar.starts, dtype="datetime64[D]"), block.size)[keep]),
    }
    for name, codes in series_keys(block, master).items():
        columns[name] = pa.array(np.repeat(codes, periods)[keep], pa.string())
    columns["demand_type"] = pa.array(np.full(int(keep.sum()), DEMAND_TYPE, dtype=object), pa.string())
    columns["quantity"] = pa.array(quantity, pa.int64())
    columns["value"] = pa.array(value, pa.float64())
    columns["observation_state"] = pa.array(labels.astype(object), pa.string())
    return pa.Table.from_pydict(columns, schema=DEMAND_SCHEMA)


def inventory_table(inventory: Inventory, master: MasterData, calendar: Calendar) -> pa.Table:
    """One row per active item × location × period, pairs in series order, periods in time order."""
    keep = inventory.active.ravel()
    periods = len(calendar.starts)
    starts = np.array(calendar.starts, dtype="datetime64[D]")
    columns: dict[str, pa.Array[Any]] = {
        "snapshot_date": pa.array(np.tile(starts, inventory.item.size)[keep]),
        "item_code": pa.array(np.repeat(master.item_codes[inventory.item], periods)[keep], pa.string()),
        "location_code": pa.array(np.repeat(master.location_codes[inventory.location], periods)[keep], pa.string()),
    }
    for name in ("on_hand", "in_transit", "allocated", "blocked"):
        columns[name] = pa.array(getattr(inventory, name).ravel()[keep], pa.int64())
    return pa.Table.from_pydict(columns, schema=INVENTORY_SCHEMA)
