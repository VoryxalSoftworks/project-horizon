"""A run's settings, read back from the configuration it was registered with; a pretrained model also names its
weights' version (#100)."""

import json
from dataclasses import replace
from datetime import date
from uuid import uuid4

import pytest

from horizon.ml import backtest, calibration, cleansing, forecast, global_model, selection, stockouts
from horizon.ml.backtest import BacktestSettings
from horizon.ml.challengers import CHALLENGERS
from horizon.ml.foundation import CHRONOS_BOLT_SMALL
from horizon.modules.forecasting.application.forecast import ForecastInputs
from horizon.modules.forecasting.application.runs import BEST_MODEL, RunSettings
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


def test_the_settings_of_a_run_made_by_an_older_method_can_be_read_but_not_computed_with() -> None:
    settings = RunSettings(window=104, backtest=SETTINGS, inventory=True)
    configuration = settings.configuration()
    methods = configuration["methods"]
    assert isinstance(methods, dict)
    older = {**configuration, "methods": {**methods, "stockouts": "in-stock-1"}}
    assert RunSettings.recorded(older) == settings
    with pytest.raises(RunInputsChanged):
        RunSettings.from_configuration(older)
    with pytest.raises(RunInputsChanged):
        RunSettings.recorded({**older, "window": "long"})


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


def test_a_run_of_the_rule_before_is_as_before() -> None:
    """The configuration of the code before runs could have inventory (#353) or average models (#28), written out: its
    SHA-256 is in the manifest of every run registered then, and a schedule repeats it."""
    settings = RunSettings(window=104, backtest=SETTINGS, challengers=("ets", "tsb"), rule=BEST_MODEL)
    configuration = settings.configuration()
    assert RunSettings.from_configuration(configuration) == settings
    assert configuration == {
        "window": 104,
        "backtest": {
            "horizon": 13,
            "step": 13,
            "decision_lag": [5, 13],
            "lag_ranges": [],
            "origins": 4,
            "quantiles": [0.1, 0.5, 0.9],
        },
        "cleansing": {"outliers": True, "outlier_k": 4.0, "stockouts": True, "respect_events": True},
        "models": ["seasonal_naive", "ets", "tsb"],
        "choose": "horizon.ml.backtest.choose_lowest_error",
        "methods": {
            "backtest": backtest.METHOD,
            "calibration": calibration.METHOD,
            "cleansing": cleansing.METHOD,
            "forecast": forecast.METHOD,
            "global_model": global_model.METHOD,
        },
    }


def test_a_new_run_averages_models_and_names_the_version_of_that_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = RunSettings(window=104, backtest=SETTINGS)
    before, new = replace(settings, rule=BEST_MODEL).configuration(), settings.configuration()
    methods = {**before["methods"], "selection": selection.METHOD}  # type: ignore[dict-item]
    assert new == {**before, "choose": "horizon.ml.selection.choose_top_k", "methods": methods}
    assert RunSettings.from_configuration(new) == settings
    with pytest.raises(RunInputsChanged):
        RunSettings.from_configuration({**new, "choose": "horizon.ml.backtest.choose_benchmark"})
    with pytest.raises(RunInputsChanged):
        RunSettings.from_configuration({**new, "choose": before["choose"]})

    monkeypatch.setattr(selection, "METHOD", "another-rule")
    assert RunSettings.from_configuration(before).rule == BEST_MODEL
    with pytest.raises(RunInputsChanged):
        RunSettings.from_configuration(new)


def test_the_stockout_rule_is_in_the_configuration_only_with_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = RunSettings(window=104, backtest=SETTINGS)
    without, given = settings.configuration(), replace(settings, inventory=True).configuration()
    methods = {"backtest", "calibration", "cleansing", "forecast", "global_model", "selection"}
    assert set(without["methods"]) == methods  # type: ignore[arg-type]
    assert given == {**without, "methods": {**without["methods"], "stockouts": stockouts.METHOD}}  # type: ignore[dict-item]
    assert RunSettings.from_configuration(given).inventory and not RunSettings.from_configuration(without).inventory

    monkeypatch.setattr(stockouts, "METHOD", "another-rule")
    assert RunSettings.from_configuration(without) == settings
    with pytest.raises(RunInputsChanged):
        RunSettings.from_configuration(given)


def test_the_forecast_names_inventory_in_its_inputs_only_when_it_has_some() -> None:
    inputs = ForecastInputs(uuid4(), date(2026, 12, 7), 104, 4)
    without = json.loads(inputs.as_json(["ets"]))
    assert set(without) == {
        "snapshot_id", "as_of", "window", "horizon", "quantiles", "cleansing", "methods", "models"
    }  # fmt: skip
    assert "stockouts" not in without["methods"]
    snapshot_id = uuid4()
    given = json.loads(replace(inputs, inventory_snapshot_id=snapshot_id).as_json(["ets"]))
    methods = {**without["methods"], "stockouts": stockouts.METHOD}
    assert given == {**without, "inventory_snapshot_id": str(snapshot_id), "methods": methods}
