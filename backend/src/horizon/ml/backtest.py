"""Rolling-origin backtesting with an untouched holdout (04-forecasting-engine §6).

The last `horizon` periods of the history are the holdout. Rolling origins before it choose the model of each
series; the holdout then says how good the choice is. The order is in the types: everything up to the choice
works on `before_holdout`, a panel that does not contain the holdout.

At every origin the history up to it is classified and cleansed anew, so nothing later reaches a model. Errors
are measured against the recorded demand. A period that is missing or limited by a stockout is not scored, since
its true demand is unknown.

A panel with `stock` also has the stockouts that inventory finds (#266), found twice. What a model learns from comes
from the demand and the balances before its origin. Which outcomes are scored comes from all the periods of the panel
(`judged`), and no model gets to see that.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Protocol

import numpy as np
import numpy.typing as npt

from horizon.ml.baselines import Forecast, seasonal_naive
from horizon.ml.classification import CLASSES, Classification, classify
from horizon.ml.cleansing import CleansingSettings, Mask, cleanse, training_target
from horizon.ml.metrics import Matrix, naive_scale
from horizon.ml.panel import OBSERVED, SEASON_LENGTH, AheadFeatures, Panel, blocks
from horizon.ml.stockouts import mark_stockouts

METHOD = "rolling-origin-1"  # changes with any change to the numbers this module gives
BENCHMARK = "seasonal_naive"
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")  # a model's name is part of a path in the lake
CHOSEN = "chosen"  # in the holdout's scores: for each series, the model chosen for it
VALUE_SHARE_A = 0.8
ALL, UNCLASSIFIED, VALUE_A = "all", "unclassified", "value_a"  # scopes, next to the demand classes

Indices = npt.NDArray[np.int64]
Vector = npt.NDArray[np.float64]
LagRange = tuple[int, int]  # first and last, both included; lag 1 is the first period after the origin


class Model(Protocol):
    """Forecasts every series of `history` (series, periods). NaN is an unknown period: before the series was
    launched, or missing. Every series has at least one known period. Every forecast must be a number that is
    not negative, and the quantiles of a period must not decrease. Parts of the series may run at the same time,
    on other machines too: a model keeps no state, and is a function of a module so that it can be pickled."""

    def __call__(
        self, history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]
    ) -> Forecast: ...


@dataclass(frozen=True, slots=True)
class GlobalInputs:
    """What a global model knows besides the history: per series of the history."""

    demand_class: npt.NDArray[np.int8]  # codes of `horizon.ml.classification`
    ahead: AheadFeatures | None  # rows for these series, or None without a calendar
    cut: int  # the period after the history, on the axis of `ahead`


@dataclass(frozen=True, slots=True)
class GlobalModel:
    """A model trained on every series at once (04-forecasting-engine §5; #27). It cannot see one part of the series
    at a time, so the parts are cleansed through the runner and the model runs once on all of them, in this process.
    `forecast(history, *, horizon, season_length, quantiles, inputs)` keeps the rules of `Model`."""

    forecast: Callable[..., Forecast]


AnyModel = Model | GlobalModel


class Runner(Protocol):
    """Applies a function to every part of the series and gives the results in the same order. `map` runs them
    one by one, and `ThreadPoolExecutor(n).map` on several cores: most of the time is in numpy, which lets other
    threads run. A cluster's runner takes its place later (04-forecasting-engine §12)."""

    def __call__[Part, Done](self, function: Callable[[Part], Done], parts: Iterable[Part], /) -> Iterable[Done]: ...


@dataclass(frozen=True, slots=True)
class BacktestSettings:
    horizon: int  # periods forecast at each origin, and the length of the holdout
    step: int  # periods between rolling origins
    decision_lag: LagRange  # the lead times that planners decide at: these choose the model
    lag_ranges: tuple[LagRange, ...] = ()  # reported too, as is the whole horizon
    origins: int = 4  # rolling; the holdout is one more
    quantiles: tuple[float, ...] = (0.1, 0.5, 0.9)

    def __post_init__(self) -> None:
        if min(self.horizon, self.step, self.origins) < 1:
            raise ValueError("horizon, step and origins must be positive")
        for first, last in (self.decision_lag, *self.lag_ranges):
            if not 1 <= first <= last <= self.horizon:
                raise ValueError(f"lags {first} to {last} are not inside the horizon, 1 to {self.horizon}")
        edges = (0.0, *self.quantiles, 1.0)
        if not self.quantiles or any(not low < high for low, high in zip(edges, edges[1:], strict=False)):
            raise ValueError("quantiles must be increasing, between 0 and 1")

    @property
    def reported_ranges(self) -> tuple[LagRange, ...]:
        return tuple(dict.fromkeys((self.decision_lag, *self.lag_ranges, (1, self.horizon))))

    def rolling_cuts(self, periods: int) -> tuple[int, ...]:
        """How many of the `periods` each rolling origin knows, oldest first. The last window ends where the
        holdout starts."""
        latest = periods - 2 * self.horizon
        earliest = latest - (self.origins - 1) * self.step
        if earliest < 1:
            raise ValueError(
                f"{self.origins} origins need a history of more than {periods - earliest} periods, got {periods}"
            )
        return tuple(range(earliest, latest + 1, self.step))


@dataclass(frozen=True, slots=True)
class Origin:
    """The forecasts of one origin and what happened. Only series with a known period before it are in it."""

    cut: int  # periods known
    models: tuple[str, ...]
    series: Indices  # rows of the panel
    point: npt.NDArray[np.float64]  # (model, series, lag)
    quantiles: npt.NDArray[np.float64]  # (model, series, lag, quantile); empty when not scored
    recorded: Matrix  # (series, lag); NaN where missing
    scored: Mask  # (series, lag)
    scale: Vector  # (series,): the error that MASE divides by; NaN or 0 for none


@dataclass(frozen=True, slots=True)
class Scopes:
    """What the scores are broken out by, from the history before the holdout."""

    demand_class: npt.NDArray[np.int8]  # (series,): a code of `classification`
    value_a: Mask  # (series,)
    unit_value: Vector | None = None  # (series,): what one unit of demand is worth; None counts units

    def masks(self) -> dict[str, Mask]:
        classes = {name: self.demand_class == code for code, name in enumerate(CLASSES)}
        everything = np.ones(len(self.demand_class), dtype=bool)
        return {ALL: everything, **classes, UNCLASSIFIED: self.demand_class >= len(CLASSES), VALUE_A: self.value_a}


@dataclass(frozen=True, slots=True)
class RollingErrors:
    """All that a choice may depend on: the errors at the decision lag, over the rolling origins."""

    models: tuple[str, ...]
    absolute_error: Matrix  # (series, model)
    demand: Vector  # (series,): recorded in the scored periods
    scored: Indices  # (series,): periods scored; 0 says nothing about the series
    scopes: Scopes
    possible: int = 0  # the periods at the decision lag, over the origins: what `scored` could be at most


Choose = Callable[[RollingErrors], Indices]  # for each series, the position of its model in `models`


@dataclass(frozen=True, slots=True)
class Score:
    """One model on one scope and lag range, over every origin of the window. WAPE and bias are None when the
    demand does not add up to more than zero: the absolute error and `share_above_zero` say what happened."""

    window: str  # "rolling" or "holdout"
    model: str
    scope: str
    lags: LagRange
    series: int  # with a scored period
    scored_periods: int
    unscored_periods: int  # missing or limited by a stockout
    demand: float
    absolute_error: float
    wape: float | None
    bias: float | None
    mase: float | None  # the mean over series and origins
    share_above_zero: float | None  # of the scored periods, those with a forecast above zero
    # Of the quantiles, when the window's are scored (the holdout's): the share of scored periods between the lowest
    # and the highest quantile (p10 to p90: the 80 % interval), and the pinball loss summed over periods, divided by
    # the demand and averaged over the quantiles (scaled CRPS, §6). None without demand or without quantiles.
    coverage: float | None = None
    pinball: float | None = None


def with_benchmark(models: Mapping[str, AnyModel]) -> dict[str, AnyModel]:
    """`models` with seasonal naive, which is always computed, first."""
    for name in models:
        if name == CHOSEN or _NAME.fullmatch(name) is None:
            raise ValueError(f"{name!r} is not a name for a model")
    return {BENCHMARK: seasonal_naive, **{name: model for name, model in models.items() if name != BENCHMARK}}


def choose_benchmark(errors: RollingErrors) -> Indices:
    return np.full(len(errors.demand), errors.models.index(BENCHMARK), dtype=np.int64)


def choose_lowest_error(errors: RollingErrors) -> Indices:
    """For each series, the model with the lowest absolute error at the decision lag over the rolling origins.

    Seasonal naive stays where nothing beats it: on a tie, on a series with no scored period (nothing to
    choose by), and where a model has no error to compare (NaN)."""
    benchmark = errors.models.index(BENCHMARK)
    absolute = np.where(np.isfinite(errors.absolute_error), errors.absolute_error, np.inf)
    best = np.argmin(absolute, axis=1)
    beats = absolute[np.arange(len(best)), best] < absolute[:, benchmark]
    return np.where(beats & (errors.scored > 0), best, benchmark).astype(np.int64)


def before_holdout(panel: Panel, settings: BacktestSettings) -> Panel:
    return _until(panel, len(panel.periods) - settings.horizon)


def forecast_origin(
    panel: Panel,
    cut: int,
    settings: BacktestSettings,
    models: Mapping[str, AnyModel],
    cleansing: CleansingSettings,
    runner: Runner = map,
    judged: Panel | None = None,
) -> Origin:
    """Forecast the `horizon` periods after the first `cut` of `panel` with every model.

    `judged` is `panel` with the stockouts found over all of its periods (`mark_stockouts`), and says only which
    outcomes are scored. It is computed when not given; a caller with several origins computes it once."""
    if not 1 <= cut <= len(panel.periods) - settings.horizon:
        raise ValueError(f"an origin after {cut} periods leaves no {settings.horizon} periods to compare with")
    local = {name: model for name, model in models.items() if not isinstance(model, GlobalModel)}
    trained = {name: model for name, model in models.items() if isinstance(model, GlobalModel)}
    parts = list(blocks(panel))
    function = partial(
        _forecast_part, cut=cut, settings=settings, models=local, cleansing=cleansing, keep_history=bool(trained)
    )
    done = list(runner(function, (_rows(panel, part) for part in parts)))
    series = np.concatenate([part.series + rows.start for part, rows in zip(done, parts, strict=True)])
    point = np.concatenate([part.point for part in done], axis=1)
    spread = np.concatenate([part.quantiles for part in done], axis=1)
    found = {name: (point[k], spread[k]) for k, name in enumerate(local)}
    if trained:
        history = np.concatenate([part.history for part in done])
        inputs = global_inputs(panel, series, np.concatenate([part.demand_class for part in done]), cut)
        for name, model in trained.items():
            made = checked(
                name,
                model.forecast(
                    history,
                    horizon=settings.horizon,
                    season_length=SEASON_LENGTH[panel.bucket],
                    quantiles=settings.quantiles,
                    inputs=inputs,
                ),
                (len(series), settings.horizon),
                len(settings.quantiles),
            )
            found[name] = (made.point, made.quantiles)
    if judged is None:
        judged = panel if panel.stock is None else mark_stockouts(panel, cleansing)[0]
    recorded, scored = outcomes(judged, cut, settings.horizon, series)
    shape = (0, len(series), settings.horizon)
    return Origin(
        cut,
        tuple(models),
        series,
        np.stack([found[name][0] for name in models]) if models else np.empty(shape),
        np.stack([found[name][1] for name in models]) if models else np.empty((*shape, len(settings.quantiles))),
        recorded,
        scored,
        np.concatenate([part.scale for part in done]),
    )


def global_inputs(panel: Panel, series: Indices, demand_class: npt.NDArray[np.int8], cut: int) -> GlobalInputs:
    """What a global model knows of `series`, besides their history up to `cut`."""
    ahead = None if panel.ahead is None else panel.ahead.rows(series)
    return GlobalInputs(demand_class, ahead, cut)


def known_series(panel: Panel, cut: int) -> Indices:
    """The series with a known period before the origin: the ones `forecast_origin` forecasts."""
    return np.flatnonzero(np.isfinite(panel.quantity[:, :cut]).any(axis=1))


def outcomes(panel: Panel, cut: int, horizon: int, series: Indices) -> tuple[Matrix, Mask]:
    """The recorded demand after the origin, and which of it is scored."""
    recorded = panel.quantity[series, cut : cut + horizon]
    return recorded, (panel.state[series, cut : cut + horizon] == OBSERVED) & np.isfinite(recorded)


def value_class_a(value: Vector) -> Mask:
    """The series that make the first 80 % of the value, largest first, with the one that crosses it."""
    worth = np.maximum(np.nan_to_num(value), 0.0)
    order = np.argsort(-worth, kind="stable")
    before = np.cumsum(worth[order]) - worth[order]
    top = np.zeros(len(worth), dtype=bool)
    top[order] = (before < VALUE_SHARE_A * worth.sum()) & (worth[order] > 0)
    return top


def scopes_of(known: Panel, value: Vector, unit_value: Vector | None = None) -> Scopes:
    """`known` is the history before the holdout with its stockouts marked, `value` what each series was worth in its
    last season, `unit_value` what one unit of it was."""
    classes: Classification = classify(known)
    return Scopes(classes.code, value_class_a(value), unit_value)


def rolling_errors(
    known: Panel, origins: Sequence[Origin], scopes: Scopes, settings: BacktestSettings
) -> RollingErrors:
    """What the choice gets to see. `known` is the history before the holdout, and an origin whose window goes
    past it is refused: it would let the holdout into the choice."""
    if any(origin.cut + settings.horizon > len(known.periods) for origin in origins):
        raise ValueError("an origin that reaches the holdout cannot choose a model")
    count = len(scopes.demand_class)
    models = origins[0].models
    absolute, demand, scored = np.zeros((count, len(models))), np.zeros(count), np.zeros(count, dtype=np.int64)
    for origin in origins:
        sums = _Sums.of(origin, settings.decision_lag)
        absolute[origin.series] += sums.absolute.T
        demand[origin.series] += sums.demand
        scored[origin.series] += sums.scored
    first, last = settings.decision_lag
    return RollingErrors(models, absolute, demand, scored, scopes, len(origins) * (last - first + 1))


def check_choice(choice: Indices, errors: RollingErrors) -> Indices:
    if choice.shape != errors.demand.shape or ((choice < 0) | (choice >= len(errors.models))).any():
        raise ValueError("a choice is the position of one of the models for every series")
    return choice


def score_window(
    window: str, origins: Sequence[Origin], scopes: Scopes, settings: BacktestSettings, choice: Indices | None = None
) -> list[Score]:
    """The scores of every model, lag range and scope over `origins`, and those of `choice` if given."""
    if choice is not None:
        origins = [_with_chosen(origin, choice) for origin in origins]
    result = []
    for lags in settings.reported_ranges:
        sums = [_Sums.of(origin, lags, settings.quantiles) for origin in origins]
        for scope, mask in scopes.masks().items():
            inside = [mask[origin.series] for origin in origins]
            for number, model in enumerate(origins[0].models):
                result.append(_score(window, model, scope, lags, origins, sums, inside, number))
    return result


@dataclass(frozen=True, slots=True)
class _Sums:
    """Per series of an origin, over the scored periods of a lag range. Scores are ratios of their totals."""

    absolute: Matrix  # (model, series)
    error: Matrix  # (model, series)
    above_zero: npt.NDArray[np.int64]  # (model, series)
    demand: Vector
    scored: Indices
    periods: int
    covered: npt.NDArray[np.int64] | None  # (model, series): between the lowest and the highest quantile
    pinball: Matrix | None  # (model, series): summed over periods and quantiles

    @staticmethod
    def of(origin: Origin, lags: LagRange, levels: Sequence[float] = ()) -> _Sums:
        span = slice(lags[0] - 1, lags[1])
        scored = origin.scored[:, span]
        recorded = np.where(scored, origin.recorded[:, span], 0.0)
        error = np.where(scored, origin.point[:, :, span] - recorded, 0.0)
        covered = pinball = None
        if origin.quantiles.shape[-1] == len(levels) and len(levels):
            spread = origin.quantiles[:, :, span]  # (model, series, lag, quantile)
            inside = (recorded[None] >= spread[..., 0]) & (recorded[None] <= spread[..., -1])
            covered = (scored & inside).sum(axis=2)
            miss = recorded[None, ..., None] - spread
            q = np.asarray(levels)
            loss = np.maximum(q * miss, (q - 1) * miss).sum(axis=3)
            pinball = np.where(scored, loss, 0.0).sum(axis=2)
        return _Sums(
            np.abs(error).sum(axis=2),
            error.sum(axis=2),
            (scored & (origin.point[:, :, span] > 0)).sum(axis=2),
            recorded.sum(axis=1),
            scored.sum(axis=1),
            scored.shape[1],
            covered,
            pinball,
        )


def _score(
    window: str,
    model: str,
    scope: str,
    lags: LagRange,
    origins: Sequence[Origin],
    sums: Sequence[_Sums],
    inside: Sequence[Mask],
    number: int,
) -> Score:
    absolute = sum(float(s.absolute[number, i].sum()) for s, i in zip(sums, inside, strict=True))
    error = sum(float(s.error[number, i].sum()) for s, i in zip(sums, inside, strict=True))
    demand = sum(float(s.demand[i].sum()) for s, i in zip(sums, inside, strict=True))
    scored = sum(int(s.scored[i].sum()) for s, i in zip(sums, inside, strict=True))
    above = sum(int(s.above_zero[number, i].sum()) for s, i in zip(sums, inside, strict=True))
    periods = sum(s.periods * int(i.sum()) for s, i in zip(sums, inside, strict=True))
    scaled = []
    for origin, s, i in zip(origins, sums, inside, strict=True):
        usable = i & (s.scored > 0) & (origin.scale > 0)  # false for a NaN scale
        scaled.append(s.absolute[number, usable] / s.scored[usable] / origin.scale[usable])
    ratios = np.concatenate(scaled)
    coverage = pinball = None
    covered_sums = [s.covered for s in sums]
    pinball_sums = [s.pinball for s in sums]
    if all(c is not None for c in covered_sums) and all(p is not None for p in pinball_sums):
        covered = sum(int(c[number, i].sum()) for c, i in zip(covered_sums, inside, strict=True) if c is not None)
        loss = sum(float(p[number, i].sum()) for p, i in zip(pinball_sums, inside, strict=True) if p is not None)
        coverage = covered / scored if scored else None
        pinball = loss / demand / origins[0].quantiles.shape[-1] if demand > 0 else None
    with_scores = np.concatenate([o.series[i & (s.scored > 0)] for o, s, i in zip(origins, sums, inside, strict=True)])
    return Score(
        window=window,
        model=model,
        scope=scope,
        lags=lags,
        series=len(np.unique(with_scores)),
        scored_periods=scored,
        unscored_periods=periods - scored,
        demand=demand,
        absolute_error=absolute,
        wape=absolute / demand if demand > 0 else None,
        bias=error / demand if demand > 0 else None,
        mase=float(ratios.mean()) if len(ratios) else None,
        share_above_zero=above / scored if scored else None,
        coverage=coverage,
        pinball=pinball,
    )


def _with_chosen(origin: Origin, choice: Indices) -> Origin:
    number = choice[origin.series]
    rows = np.arange(len(origin.series))
    return with_forecast(origin, origin.point[number, rows], origin.quantiles[number, rows])


def with_forecast(origin: Origin, point: Matrix, quantiles: npt.NDArray[np.float64]) -> Origin:
    """`origin` with one forecast more, `CHOSEN`: what the choice gives."""
    return Origin(
        origin.cut,
        (*origin.models, CHOSEN),
        origin.series,
        np.concatenate([origin.point, point[None]]),
        np.concatenate([origin.quantiles, quantiles[None]]) if origin.quantiles.shape[-1] else origin.quantiles,
        origin.recorded,
        origin.scored,
        origin.scale,
    )


@dataclass(frozen=True, slots=True)
class _Done:
    """What a part of the series gives: its rows with a known period before the origin, and their forecasts by the
    models that are not global."""

    series: Indices  # rows of the part
    point: npt.NDArray[np.float64]  # (model, series, lag)
    quantiles: npt.NDArray[np.float64]  # (model, series, lag, quantile)
    scale: Vector  # (series,): as in `Origin`
    history: Matrix  # (series, cut): the cleansed target, kept for a global model; empty otherwise
    demand_class: npt.NDArray[np.int8]  # (series,)


def _forecast_part(
    part: Panel,
    *,
    cut: int,
    settings: BacktestSettings,
    models: dict[str, Model],
    cleansing: CleansingSettings,
    keep_history: bool = False,
) -> _Done:
    known, classes, _ = mark_stockouts(_until(part, cut), cleansing)
    target = training_target(known, cleanse(known, classes, cleansing))
    series = known_series(part, cut)
    history = target[series]
    season = SEASON_LENGTH[part.bucket]
    shape = (len(series), settings.horizon)
    forecasts = [
        checked(
            name,
            model(history, horizon=settings.horizon, season_length=season, quantiles=settings.quantiles),
            shape,
            len(settings.quantiles),
        )
        for name, model in models.items()
    ]
    return _Done(
        series,
        np.stack([made.point for made in forecasts]) if forecasts else np.empty((0, *shape)),
        np.stack([made.quantiles for made in forecasts])
        if forecasts
        else np.empty((0, *shape, len(settings.quantiles))),
        naive_scale(history, season),
        history if keep_history else np.empty((0, cut)),
        classes.code[series],
    )


def checked(name: str, made: Forecast, shape: tuple[int, int], quantiles: int) -> Forecast:
    """`made`, if it keeps the rules of `Model`; raises `ValueError` otherwise."""
    if made.point.shape != shape or made.quantiles.shape != (*shape, quantiles):
        raise ValueError(f"{name} gave forecasts of the wrong shape")
    if not (np.isfinite(made.point).all() and np.isfinite(made.quantiles).all()):
        raise ValueError(f"{name} gave a forecast that is not a number")
    if (made.point < 0).any() or (made.quantiles < 0).any() or (np.diff(made.quantiles, axis=2) < 0).any():
        raise ValueError(f"{name} gave a negative forecast or quantiles that decrease")
    return made


def _until(panel: Panel, cut: int) -> Panel:
    return panel.until(cut)


def _rows(panel: Panel, rows: slice) -> Panel:
    """A part for the runner, without the features known ahead: only global models read them, here."""
    return panel.rows(rows).with_ahead(None)
