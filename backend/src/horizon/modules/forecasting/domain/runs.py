"""A forecast run: its manifest, its state and the rule for the published pointer (04-forecasting-engine §12.1)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from horizon.core.canonical.contracts import Bucket
from horizon.modules.forecasting.domain.errors import (
    ForecastingError,
    HistoryTooShort,
    InvalidRunRequest,
    ModelWeightsUnavailable,
    RunInputsChanged,
    TooManySeries,
)

RUN = "forecast_run"  # the audit log's target type
SCOPE_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"  # also the API's pattern for a scope
SCOPE = re.compile(SCOPE_PATTERN.strip("^$"))
DEFAULT_SCOPE = "default"
MARGIN = 0.05  # how much better, as a share of the error, new models must be to replace a series' old ones
# The pretrained ones of `MODELS`, and the most periods that a run with one may forecast (04-forecasting-engine §5).
PRETRAINED_MODELS = ("chronos_bolt_small",)
PRETRAINED_HORIZON = 64
# The models a run started through the API can have, and so can pin: those of `horizon.ml`, which the API does not
# import.
MODELS = (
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
    *PRETRAINED_MODELS,
)
PIN_KEYS = ("item_code", "location_code", "customer_code", "channel_code")

type Json = str | int | float | bool | None | list[Json] | dict[str, Json]


class RunStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunNotFound(ForecastingError):
    code = "run_not_found"
    status = 404
    title = "Forecast run not found"


class RunNotRunning(ForecastingError):
    """The run has ended, so there is nothing to cancel. One that failed or was cancelled never completes: a new run is
    needed."""

    code = "run_not_running"
    status = 409
    title = "Forecast run is not running"


class RunNotCompleted(ForecastingError):
    """Only a completed run can be published."""

    code = "run_not_completed"
    status = 409
    title = "Forecast run is not completed"


class OutputsInvalid(ForecastingError):
    """A table of the run is missing or differs from what was written: the run is not completed."""

    code = "run_outputs_invalid"
    status = 409
    title = "Forecast run outputs failed verification"


class RunFailure(StrEnum):
    """Why a run failed: every reason there is, so nothing else of an error is kept or shown. The first four have
    words of their own for whoever started the run; the others are for support, with the worker's log."""

    HISTORY_TOO_SHORT = HistoryTooShort.code
    TOO_MANY_SERIES = TooManySeries.code
    TIMED_OUT = "run_timed_out"  # it, or one of its steps, did not end in the time it has
    LOST = "run_lost"  # nobody marked its end (`RunRecord.seen_at`)
    INPUTS_CHANGED = RunInputsChanged.code
    OUTPUTS_INVALID = OutputsInvalid.code
    WEIGHTS_UNAVAILABLE = ModelWeightsUnavailable.code
    FAILED = "run_failed"  # anything else


# The longest a run lives, from its request: its grant's TTL, after which no worker may touch it (run_input.py).
RUN_LIFETIME = timedelta(hours=12, minutes=40)


@dataclass(frozen=True, slots=True)
class Stability:
    """What keeps the models of a series from one run to the next: they change only when the new ones have an error
    lower by `margin` than those of `previous_run`, over the rolling origins."""

    previous_run: UUID
    margin: float = MARGIN

    def __post_init__(self) -> None:
        if not 0 <= self.margin < 1:
            raise ValueError("the margin is a share of the error, from 0 to less than 1")

    def as_json(self) -> dict[str, Json]:
        return {"previous_run": str(self.previous_run), "margin": self.margin}


@dataclass(frozen=True, slots=True, kw_only=True)
class Pin:
    """A model chosen by hand for the series that have all the codes given: every key of the grain names one series,
    fewer name a group, such as an item in every location."""

    model: str
    item_code: str | None = None
    location_code: str | None = None
    customer_code: str | None = None
    channel_code: str | None = None

    def __post_init__(self) -> None:
        if not self.codes:
            raise ValueError("a pin names at least one of " + ", ".join(PIN_KEYS))

    @property
    def codes(self) -> dict[str, str]:
        given = {key: getattr(self, key) for key in PIN_KEYS}
        return {key: code for key, code in given.items() if code is not None}

    def as_json(self) -> dict[str, Json]:
        return {"model": self.model, **self.codes}


def stability_of(configuration: Mapping[str, Json]) -> Stability | None:
    """What the run of `configuration` compares its models with; None for a run that compares them with nothing."""
    raw = configuration.get("stability")
    if raw is None:
        return None
    if not isinstance(raw, dict) or not isinstance(margin := raw["margin"], int | float):
        raise TypeError("stability is a run and a margin")
    return Stability(UUID(str(raw["previous_run"])), float(margin))


def pins_of(configuration: Mapping[str, Json]) -> tuple[Pin, ...]:
    return pins_from(configuration.get("pins", []))


def pins_from(raw: Json) -> tuple[Pin, ...]:
    """The pins that `Pin.as_json` gave."""
    if not isinstance(raw, list):
        raise TypeError("pins are a list")
    found = []
    for pin in raw:
        if not isinstance(pin, dict):
            raise TypeError("a pin is an object")
        found.append(Pin(**{key: str(value) for key, value in pin.items()}))
    return tuple(found)


def compared_with(configuration: Mapping[str, Json], previous_run: UUID | None) -> dict[str, Json]:
    """`configuration` for a run that repeats it, with the run its models are compared with; None for none. A run of
    the rule before #28, which has no selection method, compares with nothing."""
    before = stability_of(configuration)
    found = {name: value for name, value in configuration.items() if name != "stability"}
    methods = configuration.get("methods")
    if previous_run is not None and isinstance(methods, dict) and "selection" in methods:
        found["stability"] = Stability(previous_run, before.margin if before else MARGIN).as_json()
    return found


@dataclass(frozen=True, slots=True, kw_only=True)
class RunRequest:
    """A run asked for through the API: what to forecast and how to backtest it. The worker turns it into the
    run's manifest with the full configuration (models, choice rule, method versions), which needs the `ml` group
    that the API does not have."""

    scope: str
    snapshot_id: UUID
    as_of: date
    horizon: int  # periods forecast
    window: int  # periods of history, with the backtest's holdout
    backtest_horizon: int  # periods forecast at each backtest origin, and the holdout's length
    step: int  # periods between rolling origins
    decision_lag: tuple[int, int]  # the lead times planners decide at: they choose the model
    origins: int
    inventory_snapshot_id: UUID | None = None  # its balances find stockouts the demand does not mark
    pins: tuple[Pin, ...] | None = None  # None: those of the scope's published run
    previous_run_id: UUID | None = None  # what its models are compared with, set when the run is asked for

    def __post_init__(self) -> None:
        if not SCOPE.fullmatch(self.scope):
            raise ValueError("a scope is lowercase letters, digits, '_' and '-', starting with a letter")
        if min(self.horizon, self.window, self.backtest_horizon, self.step, self.origins) < 1:
            raise ValueError("horizon, window, backtest horizon, step and origins must be positive")
        first, last = self.decision_lag
        if not 1 <= first <= last <= self.backtest_horizon:
            raise ValueError("the decision lag must lie inside the backtest horizon")

    @property
    def least_window(self) -> int:
        """The periods of history its backtest needs: one before the first origin, then every origin's window and the
        holdout (`BacktestSettings.rolling_cuts`)."""
        return 1 + 2 * self.backtest_horizon + (self.origins - 1) * self.step

    def check_pins(self) -> None:
        """Raise `InvalidRunRequest` for a pretrained model pinned in a run too long for it: accepted, the run could
        not be registered."""
        pinned = sorted({pin.model for pin in self.pins or ()} & set(PRETRAINED_MODELS))
        if pinned and not self._pretrained_reach:
            raise InvalidRunRequest(
                f"{', '.join(pinned)} forecasts at most {PRETRAINED_HORIZON} periods: unpin it or shorten the run"
            )

    def pins_of_published(self, pins: tuple[Pin, ...]) -> tuple[Pin, ...]:
        """The published run's `pins` that this run takes: one of a pretrained model pins nothing in a run too long for
        it, since whoever asks for the run may not know of the pin."""
        return tuple(pin for pin in pins if self._pretrained_reach or pin.model not in PRETRAINED_MODELS)

    @property
    def _pretrained_reach(self) -> bool:
        return max(self.horizon, self.backtest_horizon) <= PRETRAINED_HORIZON

    def check_history(self, bucket: Bucket, periods: Iterable[tuple[date, date]]) -> None:
        """Raise `InvalidRunRequest` for a request that can never make a run. `periods` are the first and the last
        period of each part of the data."""
        if self.window < self.least_window:
            raise InvalidRunRequest(f"the backtest needs a window of {self.least_window} periods at least")
        end = _number(self.as_of, bucket)  # the period the as-of date is in is not history
        start = end - self.window
        if not any(_number(last, bucket) >= start and _number(first, bucket) < end for first, last in periods):
            raise InvalidRunRequest("the data has no period in the window before the as-of date")


@dataclass(frozen=True, slots=True)
class RunManifest:
    """What a run's results depend on, with the code version the worker records. The same manifest gives the
    same results: `configuration` holds every setting, the models, the choice rule and the method versions."""

    scope: str
    snapshot_id: UUID
    as_of: date
    horizon: int
    configuration: Mapping[str, Json]
    inventory_snapshot_id: UUID | None = None  # none: the run knows only the stockouts the tenant's file marks

    def __post_init__(self) -> None:
        if not SCOPE.fullmatch(self.scope):
            raise ValueError("a scope is lowercase letters, digits, '_' and '-', starting with a letter")
        if self.horizon < 1:
            raise ValueError("the horizon must be positive")

    @property
    def configuration_sha256(self) -> str:
        return hashlib.sha256(canonical(self.configuration)).hexdigest()


def canonical(value: Mapping[str, Json]) -> bytes:
    """One byte string per value: sorted keys, no spaces."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


@dataclass(frozen=True, slots=True)
class RunAccuracy:
    """The holdout error of a run's chosen models over every series, at its decision lag, and seasonal naive's.
    WAPE and bias are fractions of the demand; None where the holdout had no demand."""

    lag_first: int
    lag_last: int
    series: int
    demand: float
    wape: float | None
    bias: float | None
    seasonal_naive_wape: float | None
    seasonal_naive_bias: float | None


@dataclass(frozen=True, slots=True)
class RunRecord:
    id: UUID
    scope: str
    snapshot_id: UUID
    as_of: date
    horizon: int
    configuration: Mapping[str, Json]
    configuration_sha256: str
    code_version: str
    status: RunStatus
    output_manifest_sha256: str | None
    created_at: datetime
    finished_at: datetime | None
    inventory_snapshot_id: UUID | None = None
    error_code: str | None = None  # a `RunFailure`; none for a run that failed before they were kept
    requested_by: str | None = None  # the user to tell how it ended; none for a key's run and for older ones

    def seen_at(self, now: datetime) -> RunRecord:
        """The run as it is at `now`: one that still runs after its lifetime has failed, though nobody marked it."""
        if self.status is not RunStatus.RUNNING or now - self.created_at <= RUN_LIFETIME:
            return self
        return replace(self, status=RunStatus.FAILED, error_code=RunFailure.LOST.value)

    @property
    def pins(self) -> tuple[Pin, ...]:
        return pins_of(self.configuration)

    @property
    def compared_run_id(self) -> UUID | None:
        stability = stability_of(self.configuration)
        return None if stability is None else stability.previous_run

    def chose_before(self, as_of: date, holdout: int, bucket: Bucket) -> bool:
        """Whether the run chose its models from periods before the last `holdout` ones up to `as_of`: the choice of a
        run that has seen the holdout of another must not lead to that one's."""
        settings = self.configuration.get("backtest")
        own = settings.get("horizon") if isinstance(settings, dict) else None
        if not isinstance(own, int):
            return False
        return _number(self.as_of, bucket) - own <= _number(as_of, bucket) - holdout

    def has_manifest(self, manifest: RunManifest) -> bool:
        mine = (self.scope, self.snapshot_id, self.inventory_snapshot_id, self.as_of, self.horizon)
        return (*mine, self.configuration_sha256) == (
            manifest.scope,
            manifest.snapshot_id,
            manifest.inventory_snapshot_id,
            manifest.as_of,
            manifest.horizon,
            manifest.configuration_sha256,
        )


def _number(day: date, bucket: Bucket) -> int:
    """Consecutive numbers for consecutive periods; weeks start on a Monday."""
    if bucket == "month":
        return day.year * 12 + day.month
    return day.toordinal() if bucket == "day" else (day.toordinal() - 1) // 7


def supersedes(new: RunRecord, current: RunRecord) -> bool:
    """Whether the pointer may move from `current` to `new`: a later as-of date, or the same one and a later
    start. An older run that completes late never takes the pointer back."""
    return (new.as_of, new.created_at, str(new.id)) >= (current.as_of, current.created_at, str(current.id))
