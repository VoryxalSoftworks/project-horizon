"""The canonical validator: grain, observation states and the master-data rules (01-domain-model §4.1)."""

from datetime import date
from typing import Any

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import DEMAND_HISTORY, INVENTORY_SNAPSHOT, ITEMS, LOCATIONS, Grain, InvalidGrain
from horizon.core.canonical.validation import arrow_schema, merge_reports, validate

ITEM_LOCATION_WEEK = Grain(frozenset({"item_code", "location_code"}), "week")
MONDAY, NEXT_MONDAY, TUESDAY = date(2026, 11, 30), date(2026, 12, 7), date(2026, 12, 1)


def demand(*rows: dict[str, Any]) -> pa.Table:
    defaults = {"period_start": MONDAY, "item_code": "SKU1", "location_code": "L1", "quantity": 3.0, "value": 9.0}
    full = [{**defaults, "observation_state": "observed", **row} for row in rows]
    return pa.Table.from_pylist(full, schema=arrow_schema(DEMAND_HISTORY))


def counts(table: pa.Table, grain: Grain = ITEM_LOCATION_WEEK) -> dict[tuple[str, str | None], int]:
    return validate(table, DEMAND_HISTORY, grain).counts()


def test_a_dataset_at_its_grain_passes() -> None:
    table = demand({}, {"location_code": "L2"}, {"period_start": NEXT_MONDAY})
    assert validate(table, DEMAND_HISTORY, ITEM_LOCATION_WEEK).ok


def test_a_row_without_a_grain_key_is_rejected() -> None:
    assert counts(demand({"location_code": None})) == {("grain_key_missing", "location_code"): 1}


def test_a_row_with_a_key_outside_the_grain_is_rejected() -> None:
    assert counts(demand({"customer_code": "C1"})) == {("outside_grain", "customer_code"): 1}


@pytest.mark.parametrize(("bucket", "day"), [("week", TUESDAY), ("month", date(2026, 12, 2))])
def test_a_period_off_the_bucket_is_rejected(bucket: str, day: date) -> None:
    grain = Grain(frozenset({"item_code", "location_code"}), bucket)  # type: ignore[arg-type]
    assert counts(demand({"period_start": day}), grain) == {("period_off_bucket", "period_start"): 1}


def test_any_day_fits_a_daily_grain() -> None:
    assert counts(demand({"period_start": TUESDAY}), Grain(frozenset({"item_code", "location_code"}), "day")) == {}


def test_a_duplicate_at_the_grain_is_rejected() -> None:
    report = validate(demand({}, {"quantity": 5.0}, {}), DEMAND_HISTORY, ITEM_LOCATION_WEEK)
    assert report.counts() == {("duplicate_at_grain", None): 2}
    assert report.violations[0].first_rows == (2,)


def test_a_recorded_zero_is_observed_and_a_gap_is_missing_never_zero() -> None:
    zero_and_gap = demand(
        {"quantity": 0.0, "value": 0.0},
        {"period_start": NEXT_MONDAY, "observation_state": "missing", "quantity": None, "value": None},
    )
    assert counts(zero_and_gap) == {}


def test_a_missing_period_with_a_quantity_is_rejected() -> None:
    zero_as_missing = demand({"observation_state": "missing", "quantity": 0.0, "value": None})
    assert counts(zero_as_missing) == {("missing_has_quantity", "quantity"): 1}


@pytest.mark.parametrize("state", ["observed", "censored"])
def test_a_recorded_period_needs_a_quantity(state: str) -> None:
    assert counts(demand({"observation_state": state, "quantity": None})) == {("quantity_required", "quantity"): 1}


def test_an_unknown_state_or_demand_type_is_rejected() -> None:
    grain = Grain(frozenset({"item_code", "location_code", "demand_type"}), "week")
    table = demand(
        {"observation_state": "zero", "demand_type": "invoice"}, {"location_code": "L2", "demand_type": "quote"}
    )
    assert counts(table, grain) == {("not_allowed", "observation_state"): 1, ("not_allowed", "demand_type"): 1}


def test_wrong_names_and_types_stop_the_other_checks() -> None:
    table = pa.table(
        {
            "period_start": [MONDAY],
            "item_code": ["SKU1"],
            "quantity": [3],
            "observation_state": ["observed"],
            "qty": [1.0],
        }
    )
    assert counts(table) == {("wrong_type", "quantity"): 1, ("unknown_column", "qty"): 1}


def test_optional_columns_may_be_left_out() -> None:
    table = pa.table(
        {"period_start": [MONDAY], "item_code": ["SKU1"], "quantity": [3.0], "observation_state": ["observed"]}
    )
    assert counts(table, Grain(frozenset({"item_code"}), "week")) == {}


@pytest.mark.parametrize(
    ("keys", "message"),
    [({"location_code"}, "needs"), ({"item_code", "warehouse"}, "no grain key")],
)
def test_a_grain_must_fit_the_dataset(keys: set[str], message: str) -> None:
    with pytest.raises(InvalidGrain, match=message):
        validate(demand({}), DEMAND_HISTORY, Grain(frozenset(keys), "week"))


def test_a_fact_dataset_needs_a_grain() -> None:
    with pytest.raises(ValueError, match="declare its grain"):
        validate(demand({}), DEMAND_HISTORY)


def test_validating_by_period_partition_finds_what_validating_whole_finds() -> None:
    rows = [{"period_start": NEXT_MONDAY if i % 2 else MONDAY, "location_code": f"L{i % 3}"} for i in range(12)]
    rows += [{"period_start": TUESDAY}, {"location_code": None}, {"observation_state": "missing", "quantity": 1.0}]
    table = demand(*rows)
    whole = validate(table, DEMAND_HISTORY, ITEM_LOCATION_WEEK)
    parts = []
    for day in (MONDAY, NEXT_MONDAY, TUESDAY):
        indices = [i for i, row in enumerate(table.to_pylist()) if row["period_start"] == day]
        parts.append(validate(table.take(indices), DEMAND_HISTORY, ITEM_LOCATION_WEEK))
    assert merge_reports(parts).counts() == whole.counts()
    assert whole.counts()[("duplicate_at_grain", None)] > 0


def inventory(**overrides: Any) -> pa.Table:
    row = {"snapshot_date": MONDAY, "item_code": "SKU1", "location_code": "L1", "on_hand": 4.0, **overrides}
    return pa.Table.from_pylist([row], schema=arrow_schema(INVENTORY_SNAPSHOT))


def test_an_inventory_snapshot_needs_its_balance_and_both_keys() -> None:
    grain = Grain(frozenset({"item_code", "location_code"}), "week")
    assert validate(inventory(), INVENTORY_SNAPSHOT, grain).ok
    assert validate(inventory(on_hand=None, location_code=None), INVENTORY_SNAPSHOT, grain).counts() == {
        ("null", "location_code"): 1,
        ("null", "on_hand"): 1,
    }


def items(*rows: dict[str, Any]) -> pa.Table:
    defaults = {"item_code": "SKU1", "description": "Arroz 5 kg", "uom": "UN", "lifecycle_status": "active"}
    return pa.Table.from_pylist([{**defaults, **row} for row in rows], schema=arrow_schema(ITEMS))


def test_master_data_rules() -> None:
    table = items(
        {},
        {"item_code": "SKU1"},  # duplicate key
        {"item_code": " SKU2"},  # padded code
        {"item_code": "S" * 65},  # too long
        {"item_code": "SKU3", "launch_date": NEXT_MONDAY, "end_date": MONDAY},
        {"item_code": "SKU4", "lifecycle_status": "on hold", "description": None},
    )
    assert validate(table, ITEMS).counts() == {
        ("duplicate_key", None): 1,
        ("bad_code", "item_code"): 2,
        ("out_of_order", "end_date"): 1,
        ("not_allowed", "lifecycle_status"): 1,
        ("null", "description"): 1,
    }


def test_the_schema_names_the_contract_and_its_version() -> None:
    metadata = arrow_schema(DEMAND_HISTORY).metadata
    assert metadata == {b"horizon.contract": b"demand_history", b"horizon.contract_version": b"1"}


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_nan_and_infinity_are_never_a_recorded_value(number: float) -> None:
    assert counts(demand({"quantity": number, "value": number})) == {
        ("not_finite", "quantity"): 1,
        ("not_finite", "value"): 1,
    }


def test_prices_are_not_negative_and_present_text_is_not_blank() -> None:
    table = items({"unit_cost": -0.01, "unit_price": 0.0, "description": "  "})
    assert validate(table, ITEMS).counts() == {("out_of_range", "unit_cost"): 1, ("empty_text", "description"): 1}


def test_a_location_s_state_and_municipality_are_checked() -> None:
    rows = pa.table(
        {
            "location_code": ["L1", "L2", "L3", "L4", "L5", "L6"],
            "name": ["a", "b", "c", "d", "e", "f"],
            "location_type": ["store"] * 6,
            "state": ["SP", "SP", "XX", None, "RJ", "SP"],
            "municipality_code": ["3550308", "3304557", None, "355030", "33045571", "330455"],
        }
    )
    report = validate(rows, LOCATIONS)
    found = {(v.rule, v.column): v.first_rows for v in report.violations}
    assert found == {
        ("not_allowed", "state"): (2,),
        ("bad_format", "municipality_code"): (3, 4, 5),  # a bad code is not also a mismatch
        ("state_mismatch", "municipality_code"): (1,),  # a Rio code in São Paulo
    }
