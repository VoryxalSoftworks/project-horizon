"""A run's settings, read back from the configuration it was registered with; a pretrained model also names its
weights' version (#100)."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest

from horizon.ml import backtest, calibration, cleansing, forecast, global_model, selection, stockouts
from horizon.ml.backtest import BacktestSettings
from horizon.ml.challengers import CHALLENGERS
from horizon.ml.foundation import CHRONOS_BOLT_SMALL, MAX_HORIZON, PRETRAINED
from horizon.modules.forecasting.application.forecast import ForecastInputs
from horizon.modules.forecasting.application.runs import BEST_MODEL, RunSettings
from horizon.modules.forecasting.domain.errors import RunInputsChanged
from horizon.modules.forecasting.domain.runs import (
    MODELS,
    PRETRAINED_HORIZON,
    PRETRAINED_MODELS,
    Json,
    Pin,
    RunManifest,
    RunRecord,
    RunStatus,
    Stability,
    compared_with,
)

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


def test_chronos_bolt_small_is_a_default_challenger() -> None:
    settings = RunSettings(window=60, backtest=BACKTEST)
    assert settings.challengers == (*CHALLENGERS, "chronos_bolt_small")
    assert settings.configuration()["weights"] == {"chronos_bolt_small": CHRONOS_BOLT_SMALL.sha256}


def test_a_run_registered_before_the_pretrained_default_keeps_its_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The configuration of the code before #298, written out, and its SHA-256, which is in the run's manifest. The
    versions of the methods are those of then, so that a later version of one changes nothing here."""
    methods: dict[str, Json] = {
        "backtest": "rolling-origin-1",
        "calibration": "conformal-shift-1",
        "cleansing": "median-sqrt-3",
        "forecast": "chosen-model-1",
        "global_model": "lgbm-global-1",
        "selection": "top-inverse-error-1",
    }
    for module in (backtest, calibration, cleansing, forecast, global_model, selection):
        monkeypatch.setattr(module, "METHOD", methods[module.__name__.rsplit(".", 1)[1]])
    before: dict[str, Json] = {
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
        "models": [
            "seasonal_naive",
            "ets",
            "tsb",
            "croston",
            "sba",
            "adida",
            "theta",
            "naive",
            "drift",
            "mean",
            "window_mean",
            "lgbm",
        ],
        "choose": "horizon.ml.selection.choose_top_k",
        "methods": methods,
    }
    again = RunSettings.from_configuration(before)  # to compute with: a retry, and a schedule that repeats it
    assert not again.pretrained
    assert again.configuration() == before
    manifest = RunManifest("default", uuid4(), date(2026, 12, 7), 13, again.configuration())
    assert manifest.configuration_sha256 == "6962c041bce358d62a164551f49359b64ba56ce5d0c04cc3bc65a46b79e9bee3"


def test_a_finished_run_of_an_older_pin_can_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = RunSettings(window=104, backtest=SETTINGS)
    configuration = settings.configuration()
    newer = replace(CHRONOS_BOLT_SMALL, revision="0" * 40)
    monkeypatch.setitem(PRETRAINED, "chronos_bolt_small", newer)
    assert RunSettings.recorded(configuration) == settings
    with pytest.raises(RunInputsChanged):  # never to compute: the results would not be those of its weights
        RunSettings.from_configuration(configuration)


def test_a_run_without_pretrained_models_keeps_its_configuration() -> None:
    configuration = RunSettings(window=60, backtest=BACKTEST, challengers=tuple(CHALLENGERS)).configuration()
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


def test_a_run_without_a_comparison_or_pins_keeps_its_configuration() -> None:
    settings = RunSettings(window=104, backtest=SETTINGS, challengers=tuple(CHALLENGERS))
    before = settings.configuration()
    assert set(before) == {"window", "backtest", "cleansing", "models", "choose", "methods"}
    previous = uuid4()
    pins = (Pin(model="ets", item_code="A"), Pin(model="seasonal_naive", item_code="B", location_code="1"))
    given = replace(settings, stability=Stability(previous), pins=pins)
    assert given.configuration() == before | {
        "stability": {"previous_run": str(previous), "margin": 0.05},
        "pins": [
            {"model": "ets", "item_code": "A"},
            {"model": "seasonal_naive", "item_code": "B", "location_code": "1"},
        ],
    }
    assert RunSettings.from_configuration(given.configuration()) == given


def test_a_run_pins_only_the_models_it_has() -> None:
    # What the API offers, which cannot import `horizon.ml`.
    assert (backtest.BENCHMARK, *RunSettings(window=104, backtest=SETTINGS).challengers) == MODELS
    assert (tuple(PRETRAINED), MAX_HORIZON) == (PRETRAINED_MODELS, PRETRAINED_HORIZON)
    with pytest.raises(ValueError, match="arima"):
        RunSettings(window=104, backtest=SETTINGS, pins=(Pin(model="arima", item_code="A"),))
    with pytest.raises(ValueError, match="at least one"):
        Pin(model="ets")
    with pytest.raises(ValueError, match="rule before"):
        RunSettings(window=104, backtest=SETTINGS, rule=BEST_MODEL, stability=Stability(uuid4()))
    configuration = RunSettings(window=104, backtest=SETTINGS).configuration()
    refused: tuple[dict[str, Json], ...] = (
        {"pins": [{"model": "ets"}]},
        {"pins": [{"model": "ets", "sku": "A"}]},
        {"stability": {}},
    )
    for wrong in refused:
        with pytest.raises(RunInputsChanged):
            RunSettings.from_configuration({**configuration, **wrong})


def test_a_repeated_configuration_names_the_run_it_is_compared_with() -> None:
    settings = RunSettings(window=104, backtest=SETTINGS, stability=Stability(uuid4(), 0.1))
    following = uuid4()
    repeated = compared_with(settings.configuration(), following)
    assert repeated == replace(settings, stability=Stability(following, 0.1)).configuration()  # its margin stays
    first = replace(settings, stability=None).configuration()
    assert compared_with(settings.configuration(), None) == first
    assert compared_with(first, following) == replace(settings, stability=Stability(following)).configuration()
    older = replace(settings, stability=None, rule=BEST_MODEL).configuration()
    assert compared_with(older, following) == older


@pytest.mark.parametrize(
    ("as_of", "holdout", "compared"),
    [
        (date(2026, 12, 7), 13, True),  # the same day, the same holdout
        (date(2026, 12, 14), 13, True),
        (date(2026, 11, 30), 13, False),  # it chose from a week that is in this holdout
        (date(2026, 12, 7), 14, False),
        (date(2026, 12, 14), 14, True),
    ],
)
def test_a_run_that_has_seen_the_holdout_is_not_compared_with(as_of: date, holdout: int, compared: bool) -> None:
    configuration = RunSettings(window=104, backtest=SETTINGS).configuration()
    before = RunRecord(
        id=uuid4(),
        scope="default",
        snapshot_id=uuid4(),
        as_of=date(2026, 12, 7),
        horizon=13,
        configuration=configuration,
        configuration_sha256="0" * 64,
        code_version="test",
        status=RunStatus.COMPLETED,
        output_manifest_sha256=None,
        created_at=datetime(2026, 12, 7, tzinfo=UTC),
        finished_at=None,
    )
    assert before.chose_before(as_of, holdout, "week") is compared
