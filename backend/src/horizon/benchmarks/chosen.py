"""What a run would publish for a dataset: the models of each series and the intervals from the rolling origins, scored
on the test window (04-forecasting-engine §7, §9; #28). The same functions as a run's backtest, without its storage."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import pyarrow as pa

from horizon.benchmarks.manifest import Dataset
from horizon.ml import backtest, calibration, selection
from horizon.ml.backtest import AnyModel, BacktestSettings
from horizon.ml.baselines import Forecast
from horizon.ml.classification import CLASSES
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.metrics import Matrix
from horizon.ml.panel import MISSING, OBSERVED, Panel

MIN_CELLS = 200  # fewer periods say too little about a coverage to judge it


@dataclass(frozen=True, slots=True)
class Coverage:
    """How often the test window's demand is between the lowest and the highest quantile."""

    scope: str  # "all", a demand class, "unclassified", or a lag such as "lag 3"
    cells: int
    share: float | None


def forecast_chosen(
    history: Matrix, actual: Matrix, price: Matrix, dataset: Dataset, models: Mapping[str, AnyModel],
    quantiles: tuple[float, ...],
) -> tuple[Forecast, list[Coverage]]:  # fmt: skip
    """The forecast of the test window, chosen and calibrated on four rolling origins of `history`."""
    whole = np.concatenate([history, actual], axis=1)
    started = np.maximum.accumulate(whole > 0, axis=1)  # before the first sale a series is not launched, not at zero
    count, periods = whole.shape
    panel = Panel(
        pa.table({"series": np.arange(count)}),
        dataset.bucket,
        np.arange(periods).astype("datetime64[W]").astype("datetime64[D]"),
        np.where(started, whole, np.nan),
        np.where(started, OBSERVED, MISSING).astype(np.int8),
    )
    horizon = dataset.horizon
    settings = BacktestSettings(
        horizon=horizon, step=horizon, decision_lag=(min(5, horizon), horizon), quantiles=quantiles
    )
    known, zoo, cleansing = (
        backtest.before_holdout(panel, settings),
        backtest.with_benchmark(models),
        CleansingSettings(),
    )
    value = np.nansum(known.quantity[:, -dataset.season_length :], axis=1) * price
    scopes = backtest.scopes_of(known, value, price)
    rolling = [backtest.forecast_origin(known, cut, settings, zoo, cleansing) for cut in settings.rolling_cuts(periods)]
    errors = backtest.rolling_errors(known, rolling, scopes, settings)
    weights = selection.check_weights(selection.choose_top_k(errors), errors)
    without = selection.weights_without(known, rolling, scopes, settings, selection.choose_top_k)
    residuals = [
        calibration.residuals(
            selection.blend(origin.quantiles, used[origin.series]),
            origin.recorded,
            origin.scored,
            origin.scale,
            scopes.demand_class[origin.series],
        )
        for origin, used in zip(rolling, without, strict=True)
    ]
    shifts = calibration.fit((backtest.CHOSEN,), [residuals], quantiles, horizon)

    final = backtest.forecast_origin(panel, periods - horizon, settings, zoo, cleansing)
    used, classes = weights[final.series], scopes.demand_class[final.series]
    spread = shifts.apply(
        np.zeros(len(final.series), dtype=np.int64), classes, selection.blend(final.quantiles, used), final.scale
    )
    inside = (final.recorded >= spread[..., 0]) & (final.recorded <= spread[..., -1]) & final.scored
    names = {name: classes == code for code, name in enumerate(CLASSES)}
    names = {"all": np.ones(len(classes), dtype=bool), **names, "unclassified": classes >= len(CLASSES)}
    found = [_coverage(name, inside[rows], final.scored[rows]) for name, rows in names.items()]
    found += [_coverage(f"lag {k + 1}", inside[:, k], final.scored[:, k]) for k in range(horizon)]
    # A series that has not sold yet has no forecast: nothing, as a run publishes nothing for it.
    point, bands = np.zeros((count, horizon)), np.zeros((count, horizon, len(quantiles)))
    point[final.series], bands[final.series] = selection.blend(final.point, used), spread
    return Forecast(point=point, quantiles=bands), found


def _coverage(scope: str, inside: np.ndarray, scored: np.ndarray) -> Coverage:
    cells = int(scored.sum())
    return Coverage(scope, cells, float(inside.sum()) / cells if cells else None)
