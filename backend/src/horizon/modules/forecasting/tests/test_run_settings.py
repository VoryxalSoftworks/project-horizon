"""A run's settings, read back from the configuration it was registered with; a pretrained model also names its
weights' version (#100)."""

import pytest

from horizon.ml import cleansing
from horizon.ml.backtest import BacktestSettings
from horizon.ml.challengers import CHALLENGERS
from horizon.ml.foundation import CHRONOS_BOLT_SMALL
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


def test_a_run_names_the_version_of_the_cleansing_method() -> None:
    configuration = RunSettings(window=104, backtest=SETTINGS).configuration()
    methods = configuration["methods"]
    assert isinstance(methods, dict) and methods["cleansing"] == cleansing.METHOD
    with pytest.raises(RunInputsChanged):  # a finished run of the version before #362
        RunSettings.from_configuration({**configuration, "methods": {**methods, "cleansing": "median-sqrt-2"}})


BACKTEST = BacktestSettings(horizon=4, step=4, decision_lag=(2, 3), origins=2)


def test_a_run_without_pretrained_models_keeps_its_configuration() -> None:
    configuration = RunSettings(window=60, backtest=BACKTEST).configuration()
    assert "weights" not in configuration
    assert configuration["models"] == ["seasonal_naive", *CHALLENGERS]


def test_a_run_names_a_pretrained_model_and_its_weights() -> None:
    settings = RunSettings(window=60, backtest=BACKTEST, challengers=("ets", "chronos_bolt_small"))
    configuration = settings.configuration()
    assert configuration["models"] == ["seasonal_naive", "ets", "chronos_bolt_small"]
    assert configuration["weights"] == {"chronos_bolt_small": CHRONOS_BOLT_SMALL.sha256}
    assert RunSettings.from_configuration(configuration) == settings


def test_a_run_made_with_other_weights_is_refused() -> None:
    configuration = RunSettings(window=60, backtest=BACKTEST, challengers=("chronos_bolt_small",)).configuration()
    with pytest.raises(RunInputsChanged):
        RunSettings.from_configuration({**configuration, "weights": {"chronos_bolt_small": "0" * 64}})


def test_a_model_the_worker_cannot_load_stops_the_run_without_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import builtins
    from pathlib import Path
    from typing import Any

    from horizon.modules.forecasting.application import pretrained
    from horizon.modules.forecasting.domain.errors import ModelWeightsUnavailable

    async def fetched(*_: object) -> Path:
        return Path("unused")

    real_import = builtins.__import__

    def without_foundation(name: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if name == "horizon.ml.foundation.chronos":
            raise ModuleNotFoundError("No module named 'chronos'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(pretrained, "fetch", fetched)
    monkeypatch.setattr(builtins, "__import__", without_foundation)
    with pytest.raises(ModelWeightsUnavailable, match="no foundation group"):
        asyncio.run(pretrained.run_models(None, ["ets", "chronos_bolt_small"]))  # type: ignore[arg-type]


def test_an_unknown_model_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown challengers"):
        RunSettings(window=60, backtest=BACKTEST, challengers=("chronos_2",))
