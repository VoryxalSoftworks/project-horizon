"""What a run's levels are made of when the grain has no locations, or several demand types."""

from __future__ import annotations

from datetime import date

import pyarrow as pa
import pytest

from horizon.modules.inventory.application.levels import RunForecast, levels_of
from horizon.modules.inventory.application.segments import SEGMENTS_SCHEMA
from horizon.modules.inventory.domain.policies import ItemLocation, ItemLocationPolicy, PolicySet, PolicyValues

STARTS = [date(2026, 1, 1), date(2026, 2, 1)]


def stored(types: list[str | None], points: list[float], used: list[str | None]) -> RunForecast:
    """Months of one item, a series per demand type, whose segment uses the types `used`."""
    empty = pa.nulls(len(types), pa.string())
    keys = {"item_code": pa.array(["A"] * len(types)), "location_code": empty, "customer_code": empty}
    series = pa.table({**keys, "channel_code": empty, "demand_type": pa.array(types, pa.string())})
    forecast = series.take([row for row in range(len(types)) for _ in STARTS])
    for name in ("forecast", "p10", "p50", "p90"):
        forecast = forecast.append_column(name, pa.array([point for point in points for _ in STARTS]))
    segment = {"item_code": "A", "abc": "A", "xyz": "X", "service_level": 0.98, "worth_basis": "quantity"}
    return RunForecast(
        segments=pa.Table.from_pylist([{**segment, "demand_type": name} for name in used], schema=SEGMENTS_SCHEMA),
        forecast=forecast.append_column("period_start", pa.array(STARTS * len(types), pa.date32())),
        errors=None,
        selection=series.append_column("demand_class", pa.array(["smooth"] * len(types))),
        bucket="month",
        horizon=2,
        backtest_horizon=2,
    )


def test_only_the_demand_type_of_the_segment_counts() -> None:
    policies = PolicySet(PolicyValues(lead_time_days=24, review_days=7), ())

    (row,) = levels_of(stored(["invoice", "order"], [310.0, 620.0], ["order"]), policies).to_pylist()

    assert (row["demand_type"], row["expected_demand"]) == ("order", 620)  # January's 31 days
    assert row["lead_time_demand"] == pytest.approx(480) and row["period_correlation_basis"] == "none"


def test_a_policy_without_a_location_is_of_demand_without_locations() -> None:
    values = PolicyValues(lead_time_days=38, review_days=7)  # 45 days: January and half of February
    policies = PolicySet(
        PolicyValues(),
        (ItemLocationPolicy(ItemLocation("A"), values), ItemLocationPolicy(ItemLocation("A", "L1"), PolicyValues(1.0))),
    )

    (row,) = levels_of(stored([None], [310.0], [None]), policies).to_pylist()

    assert row["location_code"] is None and row["lead_time_basis"] == "item_location"
    assert row["expected_demand"] == pytest.approx(310 + 310 * 14 / 28)


def test_an_item_location_without_a_forecast_says_so() -> None:
    policies = PolicySet(PolicyValues(lead_time_days=7), ())

    (row,) = levels_of(stored(["invoice"], [310.0], ["order"]), policies).to_pylist()

    assert (row["uncomputed"], row["order_up_to"], row["method"]) == ("no_forecast", None, None)


def test_master_data_counts_between_the_own_policy_and_the_default() -> None:
    """Each value on its own: the lead time is the item-location's, its deviation the file's, the review the default."""
    place = ItemLocation("A")
    policies = PolicySet(
        PolicyValues(lead_time_days=1, lead_time_deviation_days=1, review_days=1),
        (ItemLocationPolicy(place, PolicyValues(lead_time_days=3)),),
        {place: PolicyValues(lead_time_days=2, lead_time_deviation_days=2)},
    )

    (row,) = levels_of(stored([None], [310.0], [None]), policies).to_pylist()

    assert (row["lead_time_days"], row["lead_time_basis"]) == (3, "item_location")
    assert (row["lead_time_deviation_days"], row["lead_time_deviation_basis"]) == (2, "master_data")
    assert (row["review_days"], row["review_basis"]) == (1, "default")
    assert row["service_level_basis"] == "segment"
