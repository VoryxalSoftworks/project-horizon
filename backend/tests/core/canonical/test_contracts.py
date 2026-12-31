"""Version 1 of every canonical dataset is pinned: within a version only optional columns may be added."""

import pytest

from horizon.core.canonical.contracts import CONTRACTS

# name: {column: (type, required)}. Changing a column here is a new contract version, never an edit.
V1 = {
    "items": {
        "item_code": ("string", True),
        "description": ("string", True),
        "uom": ("string", True),
        "unit_cost": ("float64", False),
        "unit_price": ("float64", False),
        "lifecycle_status": ("string", True),
        "launch_date": ("date", False),
        "end_date": ("date", False),
        "attributes": ("string", False),
    },
    "locations": {
        "location_code": ("string", True),
        "name": ("string", True),
        "location_type": ("string", True),
        "region": ("string", False),
        "attributes": ("string", False),
        "state": ("string", False),
        "municipality_code": ("string", False),
    },
    "customers": {
        "customer_code": ("string", True),
        "name": ("string", True),
        "segment": ("string", False),
        "region": ("string", False),
        "attributes": ("string", False),
    },
    "channels": {"channel_code": ("string", True), "name": ("string", True), "attributes": ("string", False)},
    "item_locations": {
        "item_code": ("string", True),
        "location_code": ("string", True),
        "lead_time_days": ("float64", False),
        "lead_time_deviation_days": ("float64", False),
        "review_days": ("float64", False),
        "minimum_order_quantity": ("float64", False),
        "lot_multiple": ("float64", False),
        "source_location_code": ("string", False),
    },
    "unit_conversions": {
        "item_code": ("string", True),
        "from_uom": ("string", True),
        "to_uom": ("string", True),
        "factor": ("float64", True),
    },
    "hierarchy_levels": {"hierarchy": ("string", True), "level": ("int64", True), "level_name": ("string", True)},
    "hierarchy_nodes": {
        "hierarchy": ("string", True),
        "level": ("int64", True),
        "node_code": ("string", True),
        "node_name": ("string", True),
        "parent_code": ("string", False),
    },
    "hierarchy_leaves": {"hierarchy": ("string", True), "member_code": ("string", True), "node_code": ("string", True)},
    "demand_history": {
        "period_start": ("date", True),
        "item_code": ("string", False),
        "location_code": ("string", False),
        "customer_code": ("string", False),
        "channel_code": ("string", False),
        "demand_type": ("string", False),
        "quantity": ("float64", False),
        "value": ("float64", False),
        "observation_state": ("string", True),
    },
    "inventory_snapshot": {
        "snapshot_date": ("date", True),
        "item_code": ("string", True),
        "location_code": ("string", True),
        "on_hand": ("float64", True),
        "in_transit": ("float64", False),
        "allocated": ("float64", False),
        "blocked": ("float64", False),
    },
}


@pytest.mark.whole
def test_every_v1_dataset_is_pinned() -> None:
    assert {name for name, contract in CONTRACTS.items() if contract.version == 1} == set(V1)


@pytest.mark.parametrize("name", sorted(V1))
def test_v1_changes_only_by_adding_optional_columns(name: str) -> None:
    contract = CONTRACTS[name]
    current = {column.name: (column.type, column.required) for column in contract.columns}
    assert {column: current.get(column) for column in V1[name]} == V1[name], "a v1 column changed: make a v2"
    added = {column: spec for column, spec in current.items() if column not in V1[name]}
    assert all(not required for _, required in added.values()), f"new required columns need a v2: {added}"
