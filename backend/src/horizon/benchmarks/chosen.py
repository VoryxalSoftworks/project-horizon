"""What a run would publish for a dataset: the models of each series and the intervals from the rolling origins, scored
on the test window (04-forecasting-engine §7, §9; #28). The same functions as a run's backtest, without its storage."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from horizon.benchmarks.manifest import Dataset
from horizon.benchmarks.results import Coverage
from horizon.core.ranges import DECIMALS, group_range
from horizon.ml import backtest, calibration, selection
from horizon.ml.backtest import AnyModel, BacktestSettings, Indices
from horizon.ml.baselines import Forecast
from horizon.ml.classification import CLASSES
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.metrics import Matrix
from horizon.ml.panel import MISSING, OBSERVED, Panel


def forecast_chosen(
    history: Matrix, actual: Matrix, price: Matrix, dataset: Dataset, models: Mapping[str, AnyModel],
    quantiles: tuple[float, ...], levels: Sequence[Level] = (),
) -> tuple[Forecast, list[Coverage], list[Coverage]]:  # fmt: skip
    """The forecast of the test window, chosen and calibrated on four rolling origins of `history`,
    with its coverage by class and lag, and that of the ranges of the groups of `levels`."""
    if dataset.bucket != "week":
        raise ValueError(f"{dataset.name}: only weekly datasets have a choice scored")
    whole = np.concatenate([history, actual], axis=1)
    started = np.maximum.accumulate(whole > 0, axis=1)  # before the first sale a series is not launched, not at zero
    count, periods = whole.shape
    panel = Panel(
        pa.table({"series": np.arange(count)}),
        "week",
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
    errors_now = selection.errors_by_series(rolling, without, count)[final.series]
    errors_now *= np.where(np.isfinite(final.scale) & (final.scale > 0), final.scale, np.nan)[:, None]
    mean = np.where(final.scored, selection.blend(final.point, used), 0.0)
    happened = np.where(final.scored, final.recorded, 0.0)
    groups = [_level(level, final.series, mean, happened, final.scored, errors_now, quantiles) for level in levels]
    # A series that has not sold yet has no forecast: nothing, as a run publishes nothing for it.
    point, bands = np.zeros((count, horizon)), np.zeros((count, horizon, len(quantiles)))
    point[final.series], bands[final.series] = selection.blend(final.point, used), spread
    return Forecast(point=point, quantiles=bands), found, groups


@dataclass(frozen=True, slots=True)
class Level:
    """A way to put the series of a dataset in groups."""

    name: str
    group: npt.NDArray[np.int64]  # (series,): the number of its group


def levels_of(keys: Mapping[str, Sequence[str]], dataset: Dataset) -> list[Level]:
    """Every pair of a level of the items (each one, those that `item_levels` names, all together) and one of the
    locations (`location_levels`), as the rows of the planning grid nest. Not the pairs whose groups are single
    series, or all of them again."""
    places = _levels("location", keys["location_code"], dataset.location_levels)
    result: list[Level] = []
    for item, items in _levels("item", keys["item_code"], dataset.item_levels).items():
        for place, located in places.items():
            codes = [f"{a} {b}" for a, b in zip(located, items, strict=True)]
            distinct, group = np.unique(np.array(codes, dtype=str), return_inverse=True)
            name = " x ".join(part for part in (place, item) if part) or "total"
            if name == "total" or 1 < len(distinct) < len(codes):
                result.append(Level(name, group.reshape(-1).astype(np.int64)))
    return result


def _levels(member: str, codes: Sequence[str], above: Mapping[str, int] | None) -> dict[str, list[str]]:
    """The code of each series at each level of one hierarchy, the top first, whose name is empty."""
    found = {"": [""] * len(codes)}
    found |= {name: ["_".join(code.split("_")[:parts]) for code in codes] for name, parts in (above or {}).items()}
    return found | {member: list(codes)}


def _level(
    level: Level,
    series: Indices,
    forecast: Matrix,
    happened: Matrix,
    scored: npt.NDArray[np.bool_],
    errors: Matrix,
    quantiles: tuple[float, ...],
) -> Coverage:
    """How often the demand of a group is in the range a run gives it (`horizon.core.ranges`), over the periods
    with a scored series. `errors` is NaN where a series has none, and a group where none of its series has."""
    group = level.group[series]

    def summed(each: Matrix) -> Matrix:
        total = np.zeros((int(level.group.max()) + 1, each.shape[1]))
        np.add.at(total, group, each)
        return total

    points, demand, known = summed(forecast), summed(happened), summed(scored.astype(np.float64)) > 0
    sums, measured = summed(np.nan_to_num(errors)), summed(np.isfinite(errors).astype(np.float64)) > 0
    inside = periods = 0
    for number in np.unique(group):
        missed = [float(one) if there else None for one, there in zip(sums[number], measured[number], strict=True)]
        ranges = group_range(points[number].tolist(), missed, quantiles)
        if ranges is None:
            continue
        for period in np.flatnonzero(known[number]):
            periods += 1
            inside += ranges[period][0] <= round(float(demand[number, period]), DECIMALS) <= ranges[period][-1]
    return Coverage(level.name, periods, inside / periods if periods else None)


def _coverage(scope: str, inside: np.ndarray, scored: np.ndarray) -> Coverage:
    cells = int(scored.sum())
    return Coverage(scope, cells, float(inside.sum()) / cells if cells else None)
