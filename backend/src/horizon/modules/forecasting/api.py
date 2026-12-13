"""Public interface of the forecasting module, the only file other modules may import.

`profile_series` classifies the series of a demand snapshot and corrects their outliers and stockouts for one
forecast run (issue #24); given an inventory snapshot it also finds the stockouts that the demand does not mark
(issue #230). `backtest_series` measures the models on the same history: rolling origins choose one
per series, and a holdout that no choice has seen scores it (issue #25). `CHALLENGERS` (ETS and TSB) compete
with seasonal naive there, and `choose_lowest_error` picks one per series (issue #150): a caller passes both,
and the defaults stay seasonal naive alone. The run itself, which gives the run id, passes them and calls both
from a workflow, is #101.

Both need the `ml` dependency group, which the API's image does not have.
"""

from horizon.ml.backtest import BacktestSettings, Choose, Model, RollingErrors, Runner, choose_lowest_error
from horizon.ml.challengers import CHALLENGERS
from horizon.ml.cleansing import CleansingSettings
from horizon.modules.forecasting.application.backtesting import (
    SCORES_SCHEMA,
    SELECTION_SCHEMA,
    BacktestInputs,
    backtest_series,
    origin_schema,
    read_backtest,
    read_backtest_scores,
    read_selection,
)
from horizon.modules.forecasting.application.profiling import (
    CORRECTIONS_SCHEMA,
    PROFILES_SCHEMA,
    ProfilingInputs,
    profile_series,
    read_corrections,
    read_profiles,
)
from horizon.modules.forecasting.domain.errors import ForecastingError, RunInputsChanged

__all__ = [
    "CHALLENGERS",
    "CORRECTIONS_SCHEMA",
    "PROFILES_SCHEMA",
    "SCORES_SCHEMA",
    "SELECTION_SCHEMA",
    "BacktestInputs",
    "BacktestSettings",
    "Choose",
    "CleansingSettings",
    "ForecastingError",
    "Model",
    "ProfilingInputs",
    "RollingErrors",
    "RunInputsChanged",
    "Runner",
    "backtest_series",
    "choose_lowest_error",
    "origin_schema",
    "profile_series",
    "read_backtest",
    "read_backtest_scores",
    "read_corrections",
    "read_profiles",
    "read_selection",
]
