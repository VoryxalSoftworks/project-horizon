"""The groups of a run's series that have a range of their own (04-forecasting-engine §9; #401). How the range is made
is in `horizon.core.ranges`."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from horizon.modules.forecasting.domain.errors import ForecastingError


class GroupKey(StrEnum):
    """What a group of a run's series has in common: nothing, or one of their keys."""

    TOTAL = "total"
    ITEM = "item"
    LOCATION = "location"
    CUSTOMER = "customer"
    CHANNEL = "channel"

    @property
    def column(self) -> str | None:
        return None if self is GroupKey.TOTAL else f"{self.value}_code"


@dataclass(frozen=True, slots=True)
class GroupPeriod:
    period_start: date
    forecast: float  # the sum of the series' forecasts
    quantiles: tuple[tuple[float, float], ...]  # (level, value), lowest level first; empty with too few errors


@dataclass(frozen=True, slots=True)
class GroupRange:
    code: str  # empty for the total
    demand_type: str  # empty when the run's series have none: series of two types are never added
    series: int
    periods: tuple[GroupPeriod, ...]


class RunWithoutRanges(ForecastingError):
    """The run stored no errors: it was made before #401, or with the rule before #28."""

    code = "run_without_ranges"
    status = 409
    title = "Forecast run has no ranges for groups"


class UnknownGrouping(ForecastingError):
    """The run's series do not have the key they were to be grouped by."""

    code = "unknown_grouping"
    status = 422
    title = "Forecast run cannot be grouped by this key"
