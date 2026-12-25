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
)

RUN = "forecast_run"  # the audit log's target type
SCOPE_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"  # also the API's pattern for a scope
SCOPE = re.compile(SCOPE_PATTERN.strip("^$"))
DEFAULT_SCOPE = "default"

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
    """The run failed or was cancelled: it never completes, and a new run is needed."""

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
    """Why a run failed: every reason there is, so nothing else of an error is kept or shown. The first three have
    words of their own for whoever started the run; the others are for support, with the worker's log."""

    HISTORY_TOO_SHORT = HistoryTooShort.code
    TIMED_OUT = "run_timed_out"  # it, or one of its steps, did not end in the time it has
    LOST = "run_lost"  # nobody marked its end (`RunRecord.seen_at`)
    INPUTS_CHANGED = RunInputsChanged.code
    OUTPUTS_INVALID = OutputsInvalid.code
    WEIGHTS_UNAVAILABLE = ModelWeightsUnavailable.code
    FAILED = "run_failed"  # anything else


# The longest a run lives, from its request: its grant's TTL, after which no worker may touch it (run_input.py).
RUN_LIFETIME = timedelta(hours=7, minutes=40)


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

    def seen_at(self, now: datetime) -> RunRecord:
        """The run as it is at `now`: one that still runs after its lifetime has failed, though nobody marked it."""
        if self.status is not RunStatus.RUNNING or now - self.created_at <= RUN_LIFETIME:
            return self
        return replace(self, status=RunStatus.FAILED, error_code=RunFailure.LOST.value)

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
