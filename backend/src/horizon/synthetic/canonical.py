"""Tables in the canonical format, contract version 1 (01-domain-model §2 and §4.1,
docs/03-engineering/canonical-contracts.md).

The generator imports nothing from core or the modules, so the schemas are written out here; a test checks
that they equal the contracts (tests/synthetic/test_contracts.py).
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


def contract_schema(name: str, fields: list[pa.Field[Any]]) -> pa.Schema:
    """A dataset's schema, with the contract's name and version in its metadata."""
    return pa.schema(fields, metadata={b"horizon.contract": name.encode(), b"horizon.contract_version": b"1"})


def _required(name: str, type_: pa.DataType) -> pa.Field[Any]:
    return pa.field(name, type_, nullable=False)


def _optional(name: str, type_: pa.DataType) -> pa.Field[Any]:
    return pa.field(name, type_)


DEMAND_SCHEMA = contract_schema(
    "demand_history",
    [
        _required("period_start", pa.date32()),
        _optional("item_code", pa.string()),
        _optional("location_code", pa.string()),
        _optional("customer_code", pa.string()),
        _optional("channel_code", pa.string()),
        _optional("demand_type", pa.string()),
        _optional("quantity", pa.float64()),
        _optional("value", pa.float64()),
        _required("observation_state", pa.string()),
    ],
)


# One row of inventory_snapshot is the opening balance of an item at a location in one period.
INVENTORY_GRAIN = ("snapshot_date", "item_code", "location_code")
INVENTORY_SCHEMA = contract_schema(
    "inventory_snapshot",
    [
        _required("snapshot_date", pa.date32()),
        _required("item_code", pa.string()),
        _required("location_code", pa.string()),
        _required("on_hand", pa.float64()),
        _optional("in_transit", pa.float64()),
        _optional("allocated", pa.float64()),
        _optional("blocked", pa.float64()),
        _optional("on_order", pa.float64()),
    ],
)
MASTER_SCHEMAS = {
    "items": contract_schema(
        "items",
        [
            _required("item_code", pa.string()),
            _required("description", pa.string()),
            _required("uom", pa.string()),
            _optional("unit_cost", pa.float64()),
            _optional("unit_price", pa.float64()),
            _required("lifecycle_status", pa.string()),
            _optional("launch_date", pa.date32()),
            _optional("end_date", pa.date32()),
            _optional("attributes", pa.string()),
        ],
    ),
    "locations": contract_schema(
        "locations",
        [
            _required("location_code", pa.string()),
            _required("name", pa.string()),
            _required("location_type", pa.string()),
            _optional("region", pa.string()),
            _optional("attributes", pa.string()),
            _optional("state", pa.string()),
            _optional("municipality_code", pa.string()),
        ],
    ),
    "customers": contract_schema(
        "customers",
        [
            _required("customer_code", pa.string()),
            _required("name", pa.string()),
            _optional("segment", pa.string()),
            _optional("region", pa.string()),
            _optional("attributes", pa.string()),
        ],
    ),
    "channels": contract_schema(
        "channels",
        [_required("channel_code", pa.string()), _required("name", pa.string()), _optional("attributes", pa.string())],
    ),
    "hierarchy_levels": contract_schema(
        "hierarchy_levels",
        [_required("hierarchy", pa.string()), _required("level", pa.int64()), _required("level_name", pa.string())],
    ),
    "hierarchy_nodes": contract_schema(
        "hierarchy_nodes",
        [
            _required("hierarchy", pa.string()),
            _required("level", pa.int64()),
            _required("node_code", pa.string()),
            _required("node_name", pa.string()),
            _optional("parent_code", pa.string()),
        ],
    ),
    "hierarchy_leaves": contract_schema(
        "hierarchy_leaves",
        [
            _required("hierarchy", pa.string()),
            _required("member_code", pa.string()),
            _required("node_code", pa.string()),
        ],
    ),
}


def master_tables(master: MasterData, calendar: Calendar) -> dict[str, pa.Table]:
    items = master.items
    periods = len(calendar.starts)
    launch = [calendar.starts[i] if i > 0 else None for i in items.launch_index]
    end = [calendar.starts[i] - timedelta(days=1) if i < periods else None for i in items.end_index]
    nodes = master.nodes
    leaves = (
        ("product", items.codes, items.parent_codes),
        ("location", master.locations.codes, master.locations.parent_codes),
        ("customer", master.customers.codes, master.customers.parent_codes),
        ("channel", tuple(c[0] for c in CHANNELS), tuple(c[2] for c in CHANNELS)),
    )
    columns: dict[str, dict[str, Any]] = {
        "items": {
            "item_code": items.codes,
            "description": items.descriptions,
            "uom": items.uoms,
            "unit_cost": items.unit_cost,
            "unit_price": items.unit_price,
            "lifecycle_status": ["discontinued" if e is not None else "active" for e in end],
            "launch_date": launch,
            "end_date": end,
        },
        "locations": {
            "location_code": master.locations.codes,
            "name": master.locations.names,
            "location_type": master.locations.types,
        },
        "customers": {"customer_code": master.customers.codes, "name": master.customers.names},
        "channels": {"channel_code": [c[0] for c in CHANNELS], "name": [c[1] for c in CHANNELS]},
        "hierarchy_levels": {
            "hierarchy": [h for h, levels in LEVELS.items() for _ in levels],
            "level": [n for levels in LEVELS.values() for n in range(1, len(levels) + 1)],
            "level_name": [name for levels in LEVELS.values() for name in levels],
        },
        "hierarchy_nodes": {
            "hierarchy": [n.hierarchy for n in nodes],
            "level": [n.level for n in nodes],
            "node_code": [n.code for n in nodes],
            "node_name": [n.name for n in nodes],
            "parent_code": [n.parent_code for n in nodes],
        },
        "hierarchy_leaves": {
            "hierarchy": [h for h, codes, _ in leaves for _ in codes],
            "member_code": [code for _, codes, _ in leaves for code in codes],
            "node_code": [parent for _, _, parents in leaves for parent in parents],
        },
    }
    tables = {}
    for name, values in columns.items():
        schema = MASTER_SCHEMAS[name]
        present = pa.schema([schema.field(column) for column in values]).with_metadata(schema.metadata)
        tables[name] = pa.Table.from_pydict(
            values, schema=present
        )  # optional columns the generator has no data for are left out
    return tables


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
    columns["quantity"] = pa.array(quantity, pa.float64())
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
        columns[name] = pa.array(getattr(inventory, name).ravel()[keep], pa.float64())
    # The ERP that is imitated does not say what its suppliers owe.
    columns["on_order"] = pa.nulls(int(keep.sum()), pa.float64())
    return pa.Table.from_pydict(columns, schema=INVENTORY_SCHEMA)
