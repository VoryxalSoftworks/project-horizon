"""Conformal calibration of the quantiles (04-forecasting-engine §9; #27).

Each model's quantiles are shifted so that, over the rolling origins, the recorded demand falls below quantile q in
a share q of the scored periods. A shift is learned for each model, demand class, lag and quantile, from the
residuals of the rolling origins divided by each series' scale (the error of seasonal naive, as MASE divides by),
so one shift fits large and small series. A class with fewer than `MIN_CELLS` residuals at a lag takes the shift of
all classes at that lag; a lag with fewer takes none.

The holdout is never read: the shifts are fixed before it is forecast, and the holdout's coverage and pinball loss
say how well they hold.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from horizon.ml.classification import CLASSES
from horizon.ml.metrics import Matrix

METHOD = "conformal-shift-1"  # changes with any change to the numbers this module gives
MIN_CELLS = 200
CLASS_CODES = len(CLASSES) + 1  # the demand classes, then unclassified


@dataclass(frozen=True, slots=True)
class Residuals:
    """The scored periods of one model over the rolling origins."""

    demand_class: npt.NDArray[np.int64]  # (cells,): a class code
    lag: npt.NDArray[np.int64]  # (cells,), from 1
    residual: Matrix  # (cells, quantiles): (recorded - quantile) / scale


def residuals(
    quantiles: npt.NDArray[np.float64],
    recorded: Matrix,
    scored: npt.NDArray[np.bool_],
    scale: npt.NDArray[np.float64],
    demand_class: npt.NDArray[np.int8],
) -> Residuals:
    """The residuals of one origin: `quantiles` (series, lag, quantile), `recorded` and `scored` (series, lag),
    `scale` and `demand_class` (series,). A series without a positive scale has none."""
    series, lags = recorded.shape
    usable = scored & np.isfinite(recorded) & (np.isfinite(scale) & (scale > 0))[:, None]
    rows, columns = np.nonzero(usable)
    residual = (recorded[rows, columns][:, None] - quantiles[rows, columns]) / scale[rows][:, None]
    return Residuals(_class_code(demand_class[rows]), (columns + 1).astype(np.int64), residual)


@dataclass(frozen=True, slots=True)
class Calibration:
    """Shifts in units of each series' scale."""

    models: tuple[str, ...]
    quantiles: tuple[float, ...]
    shift: npt.NDArray[np.float64]  # (model, class code, lag, quantile)
    cells: npt.NDArray[np.int64]  # (model, class code, lag): the class's own residuals

    def apply(
        self,
        model: npt.NDArray[np.int64],
        demand_class: npt.NDArray[np.int8],
        quantiles: npt.NDArray[np.float64],
        scale: npt.NDArray[np.float64],
    ) -> npt.NDArray[np.float64]:
        """`quantiles` (series, lag, quantile) of the models at positions `model`, shifted: never below zero and
        never decreasing. A series without a positive scale keeps its own. Lags past the calibrated ones take the
        shift of the last: a forecast may reach further than the backtest's horizon."""
        lags = np.minimum(np.arange(quantiles.shape[1]), self.shift.shape[2] - 1)
        unit = np.where(np.isfinite(scale) & (scale > 0), scale, 0.0)
        shift = self.shift[model, _class_code(demand_class)][:, lags]  # (series, lag, quantile)
        return np.sort(np.maximum(quantiles + shift * unit[:, None, None], 0.0), axis=2)


def fit(
    models: Sequence[str], found: Sequence[Sequence[Residuals]], quantiles: Sequence[float], lags: int
) -> Calibration:
    """The shifts of each of `models`, from its residuals in `found` (one list per model, an item per origin)."""
    levels = np.asarray(quantiles)
    shift = np.zeros((len(models), CLASS_CODES, lags, len(levels)))
    cells = np.zeros((len(models), CLASS_CODES, lags), dtype=np.int64)
    for number, origins in enumerate(found):
        if not origins:
            continue
        demand_class = np.concatenate([part.demand_class for part in origins])
        lag = np.concatenate([part.lag for part in origins])
        residual = np.concatenate([part.residual for part in origins]).reshape(-1, len(levels))
        for step in range(1, lags + 1):
            at = lag == step
            every = _shift(residual[at], levels)
            for code in range(CLASS_CODES):
                own = at & (demand_class == code)
                cells[number, code, step - 1] = int(own.sum())
                shift[number, code, step - 1] = _shift(residual[own], levels) if own.sum() >= MIN_CELLS else every
    return Calibration(tuple(models), tuple(float(q) for q in levels), shift, cells)


def combine(parts: Sequence[Calibration]) -> Calibration:
    """The calibrations of some models, each fitted alone, as one."""
    if not parts:
        raise ValueError("nothing to combine")
    if len({part.quantiles for part in parts}) > 1:
        raise ValueError("the calibrations are of other quantiles")
    return Calibration(
        tuple(model for part in parts for model in part.models),
        parts[0].quantiles,
        np.concatenate([part.shift for part in parts]),
        np.concatenate([part.cells for part in parts]),
    )


def _shift(residual: Matrix, levels: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """For each quantile q, the q-th quantile of its residuals; none with fewer than `MIN_CELLS` of them."""
    if len(residual) < MIN_CELLS:
        return np.zeros(len(levels))
    return np.array([np.quantile(residual[:, k], q, method="inverted_cdf") for k, q in enumerate(levels)])


def _class_code(demand_class: npt.NDArray[np.int8]) -> npt.NDArray[np.int64]:
    return np.minimum(demand_class.astype(np.int64), CLASS_CODES - 1)
