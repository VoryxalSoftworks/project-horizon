"""The stored weights of a run are read back only for the selection they were made with (issue #28)."""

import pyarrow as pa
import pytest

from horizon.modules.forecasting.application.backtesting import weights_of
from horizon.modules.forecasting.domain.errors import RunInputsChanged

MODELS = ("seasonal_naive", "tsb", "ets")
CHOSEN = pa.table({"item_code": ["A", "B"], "model": ["ets+tsb", "seasonal_naive"]})
WEIGHTS = {"item_code": ["A", "A", "B"], "model": ["tsb", "ets", "seasonal_naive"], "weight": [0.25, 0.75, 1.0]}


def test_the_weights_come_back_by_series_and_model() -> None:
    assert weights_of(pa.table(WEIGHTS), CHOSEN, MODELS).tolist() == [[0, 0.25, 0.75], [1, 0, 0]]


@pytest.mark.parametrize(
    "change",
    [
        {"item_code": ["A", "B", "B"]},  # other series
        {"model": ["tsb", "arima", "seasonal_naive"]},  # a model the run does not have
        {"model": ["tsb", "seasonal_naive", "seasonal_naive"]},  # as many models, but others
        {"item_code": ["A", "B"], "model": ["tsb", "seasonal_naive"], "weight": [1.0, 1.0]},
    ],
)
def test_weights_of_another_selection_are_refused(change: dict[str, list[object]]) -> None:
    with pytest.raises(RunInputsChanged):
        weights_of(pa.table({**WEIGHTS, **change}), CHOSEN, MODELS)
