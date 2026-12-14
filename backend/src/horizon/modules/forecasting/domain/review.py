"""What the forecast review screen draws for one series (issue #102): pure, so the API computes it without the
`ml` group.

`seasonal_naive` is the benchmark of `horizon.ml.baselines.seasonal_naive` for one series, without quantiles: it
repeats the last season of the history, or the last value when the history is not longer than a season. The API
applies it to the recorded history, so where the run's cleansing corrected a period the line can differ from the
backtest's benchmark, which saw the corrected history."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from horizon.core.canonical.contracts import Bucket
from horizon.modules.forecasting.domain.errors import ForecastingError

SEASON_LENGTH: dict[Bucket, int] = {"day": 7, "week": 52, "month": 12}  # as horizon.ml.panel.SEASON_LENGTH
SEASONS_SHOWN = 3  # history drawn before the first forecast period, in seasons


def step(day: date, periods: int, bucket: Bucket) -> date:
    """The period `periods` after (or, negative, before) the period that starts on `day`."""
    if bucket == "day":
        return day + timedelta(days=periods)
    if bucket == "week":
        return day + timedelta(weeks=periods)
    months = day.year * 12 + day.month - 1 + periods
    return date(months // 12, months % 12 + 1, 1)


def periods(first: date, count: int, bucket: Bucket) -> list[date]:
    return [step(first, number, bucket) for number in range(count)]


def history_start(start: date, bucket: Bucket, horizon: int) -> date:
    """The first period drawn: three seasons before the forecast's first period `start`, or twice the horizon if
    that is longer."""
    return step(start, -max(SEASONS_SHOWN * SEASON_LENGTH[bucket], 2 * horizon), bucket)


def seasonal_naive(history: Sequence[float | None], horizon: int, season_length: int) -> list[float | None]:
    """The benchmark's forecast of the `horizon` periods after `history` (None: an unknown period)."""
    known = [index for index, value in enumerate(history) if value is not None]
    if not known or horizon < 1:
        return [None] * max(horizon, 0)
    span = len(history) - known[0]
    lag = season_length if span > season_length else 1
    last = history[known[-1]]
    season: list[float | None] = []
    for position in range(lag):  # the season that ends with the history, position by position
        value = None
        for index in range(len(history) - lag + position, -1, -lag):  # the latest season that knows it
            if history[index] is not None:
                value = history[index]
                break
        season.append(value if value is not None else last)
    return [max(float(season[number % lag] or 0.0), 0.0) for number in range(horizon)]


@dataclass(frozen=True, slots=True)
class SeriesKeys:
    series_id: int  # cityHash64 of the grain's keys: an opaque id, sent as a string (it exceeds 2^53)
    item_code: str
    location_code: str
    customer_code: str
    channel_code: str
    demand_type: str


@dataclass(frozen=True, slots=True)
class ForecastPoint:
    period_start: date
    lag: int
    model: str
    forecast: float
    quantiles: tuple[tuple[float, float], ...]  # (level, value), lowest level first


@dataclass(frozen=True, slots=True)
class SeriesChart:
    keys: SeriesKeys
    history: tuple[tuple[date, float | None], ...]  # every period from `history_start`, None where unknown
    forecast: tuple[ForecastPoint, ...]
    seasonal_naive: tuple[tuple[date, float | None], ...]  # over the forecast's periods


class RunNotProjected(ForecastingError):
    """The run's projections are not loaded into the serving store (yet, or ever: a run made without ClickHouse)."""

    code = "run_not_projected"
    status = 409
    title = "Forecast run is not projected"


class SeriesNotFound(ForecastingError):
    code = "series_not_found"
    status = 404
    title = "Series not found in this run"
