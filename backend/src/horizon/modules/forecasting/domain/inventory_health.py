"""How a run's inventory policies compare with the newest stock balances (06-inventory-optimization §9; #489).

With a periodic review the stock position is expected to move between the reorder point and the order-up-to level: below
the first it is at risk, above the second it is in excess. Both levels come from the service level and the lead time the
tenant set, so no other threshold is needed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from horizon.core.canonical.contracts import Bucket
from horizon.modules.forecasting.domain.errors import ForecastingError
from horizon.modules.forecasting.domain.review import step

OLD_AFTER = timedelta(days=7)  # past the end of the balances' period: time to send the next file
NOT_IN_RUN = "not_in_run"  # why there are no levels, besides the reasons of the policies: the run does not have it


class StockState(StrEnum):
    """One per item-location, the first that applies in this order of checks: `NO_BALANCE`, `NO_LEVELS`,
    `OUT_OF_STOCK`, `AT_RISK`, `EXCESS`, `HEALTHY`. Lists show them in the order below."""

    OUT_OF_STOCK = "out_of_stock"
    AT_RISK = "at_risk"
    EXCESS = "excess"
    NO_BALANCE = "no_balance"
    NO_LEVELS = "no_levels"
    HEALTHY = "healthy"


class HealthGroupKey(StrEnum):
    SEGMENT = "segment"
    LOCATION = "location"


@dataclass(frozen=True, slots=True)
class Balances:
    """The balances a run is compared with: the last day of an inventory snapshot."""

    snapshot_id: UUID
    day: date
    bucket: Bucket
    created_at: datetime

    def old(self, today: date) -> bool:
        """Whether the next balances are late: more than a period of their grain and `OLD_AFTER` went by."""
        return today > step(self.day, 1, self.bucket) + OLD_AFTER


@dataclass(frozen=True, slots=True)
class HealthGroup:
    code: str | None  # None for the total, and for the item-locations that the run does not have
    states: dict[StockState, int]
    median_coverage_days: float | None

    @property
    def item_locations(self) -> int:
        return sum(self.states.values())

    @property
    def flagged(self) -> int:
        """How many are out of stock or at risk."""
        return self.states[StockState.OUT_OF_STOCK] + self.states[StockState.AT_RISK]


@dataclass(frozen=True, slots=True)
class HealthFilter:
    segment: str | None = None
    location_code: str | None = None
    item_code: str | None = None
    state: StockState | None = None


@dataclass(frozen=True, slots=True)
class ItemLocationHealth:
    item_code: str
    location_code: str | None
    demand_type: str | None
    segment: str | None
    state: StockState
    on_hand: float | None
    in_transit: float | None
    on_order: float | None
    allocated: float | None
    blocked: float | None
    available: float | None
    position: float | None
    daily_demand: float | None
    coverage_days: float | None
    lead_time_days: float | None
    review_days: float | None
    reorder_point: float | None
    order_up_to: float | None
    gap: float | None
    gap_days: float | None
    uncomputed: str | None


class NoInventoryBalances(ForecastingError):
    """The tenant sent no stock balances, or they are not loaded yet."""

    code = "inventory_balances_missing"
    status = 409
    title = "No inventory balances to compare with"
