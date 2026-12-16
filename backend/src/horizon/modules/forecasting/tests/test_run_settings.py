"""A run's settings name its models; a pretrained one also names its weights' version (#100)."""

import pytest

from horizon.ml.backtest import BacktestSettings
from horizon.ml.foundation import CHRONOS_BOLT_SMALL
from horizon.modules.forecasting.application.runs import RunSettings
from horizon.modules.forecasting.domain.errors import RunInputsChanged

BACKTEST = BacktestSettings(horizon=4, step=4, decision_lag=(2, 3), origins=2)


def test_a_run_without_pretrained_models_keeps_its_configuration() -> None:
    configuration = RunSettings(window=60, backtest=BACKTEST).configuration()
    assert "weights" not in configuration
    assert configuration["models"] == ["seasonal_naive", "ets", "tsb"]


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
