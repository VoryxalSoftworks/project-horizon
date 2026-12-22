"""A run's settings, read back from the configuration it was registered with."""

import pytest

from horizon.ml.backtest import BacktestSettings
from horizon.modules.forecasting.application.runs import RunSettings
from horizon.modules.forecasting.domain.errors import RunInputsChanged

SETTINGS = BacktestSettings(horizon=13, step=13, decision_lag=(5, 13))


def test_a_run_registered_with_fewer_challengers_keeps_them() -> None:
    # A run registered before a challenger was added is retried with the models of its manifest.
    older = RunSettings(window=104, backtest=SETTINGS, challengers=("ets", "tsb")).configuration()
    again = RunSettings.from_configuration(older)
    assert again.challengers == ("ets", "tsb")
    assert again.configuration() == older
    assert "arima" not in RunSettings(window=104, backtest=SETTINGS).challengers


def test_a_run_may_not_name_arima() -> None:
    # About 13 h of one core for 100,000 series: past the compute window until the cluster runner.
    with pytest.raises(ValueError, match="arima"):
        RunSettings(window=104, backtest=SETTINGS, challengers=("ets", "arima"))


def test_a_model_this_code_does_not_have_is_refused() -> None:
    configuration = RunSettings(window=104, backtest=SETTINGS).configuration()
    with pytest.raises(RunInputsChanged):
        RunSettings.from_configuration({**configuration, "models": ["seasonal_naive", "prophet"]})
