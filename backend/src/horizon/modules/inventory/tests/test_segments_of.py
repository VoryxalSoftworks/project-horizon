"""What an item-location is worth when the demand type used has no values."""

from __future__ import annotations

from datetime import date

import numpy as np
import pyarrow as pa

from horizon.ml.panel import OBSERVED, Panel, complete_periods
from horizon.modules.forecasting.api import RunHistory
from horizon.modules.inventory.application.segments import segments_of
from horizon.modules.inventory.domain.segmentation import SegmentationSettings


def test_orders_without_a_value_are_classed_by_quantity_even_when_invoices_have_one() -> None:
    series = pa.table({"demand_type": ["invoice", "order", "order"], "item_code": ["A", "A", "B"]})
    quantity = np.repeat([[9.0], [10.0], [1.0]], 6, axis=1)
    periods = complete_periods("month", date(2026, 7, 1), 6)
    panel = Panel(series, "month", periods, quantity, np.full((3, 6), OBSERVED, dtype=np.int8))
    history = RunHistory(panel, np.array([540.0, np.nan, np.nan]), np.array([54.0, 60.0, 6.0]))

    rows = segments_of(history, SegmentationSettings()).to_pylist()

    assert [(r["item_code"], r["demand_type"], r["abc"], r["worth"], r["worth_basis"]) for r in rows] == [
        ("A", "order", "A", 60.0, "quantity"),
        ("B", "order", "B", 6.0, "quantity"),
    ]
