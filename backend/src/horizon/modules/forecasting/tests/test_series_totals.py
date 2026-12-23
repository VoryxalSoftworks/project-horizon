"""What a series was worth in its last season, which makes the top value class."""

from datetime import date

import pyarrow as pa

from horizon.core.canonical.contracts import DEMAND_HISTORY
from horizon.core.canonical.validation import arrow_schema
from horizon.ml.panel import complete_periods
from horizon.modules.forecasting.application.backtesting import _SeriesTotals

PERIODS = complete_periods("month", date(2026, 4, 1), 2)  # February and March
SERIES = pa.table({"item_code": ["A", "B", "C"], "location_code": ["1", "1", "1"]})


def totals(rows: list[tuple[str, date, float | None, float | None]]) -> _SeriesTotals:
    """Each row as a file of its own."""
    result = _SeriesTotals(["item_code", "location_code"], PERIODS)
    for item, day, quantity, value in rows:
        row = {"item_code": item, "location_code": "1", "period_start": day, "quantity": quantity, "value": value}
        result.add(pa.Table.from_pylist([row], schema=arrow_schema(DEMAND_HISTORY)))
    return result


def test_only_the_periods_asked_for_count_over_all_files() -> None:
    found = totals(
        [
            ("B", date(2026, 1, 1), 1.0, 1000.0),  # before
            ("B", date(2026, 2, 1), 1.0, 20.0),
            ("A", date(2026, 2, 1), 9.0, 3.0),
            ("B", date(2026, 3, 1), 1.0, 22.0),
            ("B", date(2026, 4, 1), 1.0, 1000.0),  # after
            ("A", date(2026, 3, 1), 9.0, None),
        ]
    )
    worth, basis, unit = found.by_series(SERIES)
    assert basis == "value" and worth.tolist() == [3.0, 42.0, 0.0]
    assert unit is not None and unit.tolist() == [3 / 18, 21.0, 0.0]  # per unit, so C has none


def test_the_quantity_is_used_when_no_row_has_a_value() -> None:
    worth, basis, unit = totals([("A", date(2026, 2, 1), 9.0, None), ("C", date(2026, 3, 1), 2.0, None)]).by_series(
        SERIES
    )
    assert basis == "quantity" and worth.tolist() == [9.0, 0.0, 2.0] and unit is None


def test_a_history_without_rows_is_worth_nothing() -> None:
    worth, _, _ = totals([]).by_series(SERIES)
    assert worth.tolist() == [0.0, 0.0, 0.0]
