"""Purchase and transfer suggestions and their life (06-inventory-optimization §6, issues #46 and #127).

A calculation proposes purchases, and transfers between the locations of a supply network. A planner changes, accepts
or rejects each, and a release takes the accepted ones to the customer's ERP, once. Pure: no I/O, and no numpy, since
the API imports it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

from horizon.modules.inventory.domain.errors import InvalidOrderQuantity

MAX_DECISIONS = 500  # suggestions of one request
MAX_RELEASED = 50_000  # suggestions of one release
_EXACT = 1e-9  # what a division of floats may be off by, relative to its result
DECIMALS = 6  # of a quantity: far below any unit of measure, and above what sums of floats are off by


class State(StrEnum):
    """`EXPIRED` is a proposal of a calculation that is not the newest. It is worked out when read, never stored."""

    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPORTED = "exported"
    EXPIRED = "expired"


class Kind(StrEnum):
    PURCHASE = "purchase"  # from a supplier
    TRANSFER = "transfer"  # from the location that supplies this one


class LimitedBy(StrEnum):
    """Why a transfer is less than what was asked for."""

    SOURCE_STOCK = "source_stock"
    SOURCE_CAPACITY = "source_capacity"
    ROUTE_CAPACITY = "route_capacity"


class RejectionReason(StrEnum):
    ENOUGH_STOCK = "enough_stock"
    ALREADY_ORDERED = "already_ordered"
    DEMAND_TOO_HIGH = "demand_too_high"
    SUPPLIER_UNAVAILABLE = "supplier_unavailable"
    ITEM_ENDING = "item_ending"
    BUDGET = "budget"
    OTHER = "other"


class CalculationStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


def order_quantity(need: float, minimum: float | None, lot: float | None) -> float:
    """The smallest quantity that covers `need`, is at least the minimum, and is a whole number of lots. Without a lot
    it is a whole number of units."""
    size = lot or 1.0
    lots = max(need, minimum or 0.0) / size
    return round(math.ceil(lots - _EXACT * max(1.0, lots)) * size, DECIMALS)


def check_quantity(quantity: float, minimum: float | None, lot: float | None) -> None:
    """Raises `InvalidOrderQuantity` for one that the supplier would not take."""
    if not (math.isfinite(quantity) and quantity > 0):
        raise InvalidOrderQuantity("a quantity is above zero")
    if minimum is not None and quantity < minimum:
        raise InvalidOrderQuantity(f"the minimum order quantity is {minimum:g}")
    size = lot or 1.0
    lots = quantity / size
    if abs(lots - round(lots)) > _EXACT * max(1.0, lots):
        raise InvalidOrderQuantity(f"the quantity is a multiple of {size:g}")


@dataclass(frozen=True, slots=True)
class Calculation:
    id: UUID
    plan_version_id: UUID
    run_id: UUID
    edits_seq: int
    status: CalculationStatus
    error_code: str | None
    created_at: datetime
    created_by: str
    finished_at: datetime | None
    order_date: date | None  # the day it counts from
    balance_day: date | None
    proposed: int | None  # purchases
    transfers: int
    network_version: int | None  # None: without a supply network
    skipped: dict[str, int] | None  # the item-locations without a proposal, by reason


@dataclass(frozen=True, slots=True)
class UnconvertedItem:
    """An item that a calculation could not count in the unit of a limit."""

    item_code: str
    uom: str | None  # its own unit; None: master data does not describe the item
    unit: str  # the limit's


@dataclass(frozen=True, slots=True)
class Recommendation:
    id: UUID
    calculation_id: UUID
    kind: Kind
    state: State
    revision: int
    item_code: str
    location_code: str
    source_location_code: str | None  # of a transfer
    order_date: date
    lead_time_days: float
    expected_receipt: date
    quantity: float
    suggested_quantity: float
    requested_quantity: float | None  # of a transfer: before its source's stock and the limits
    limited_by: LimitedBy | None
    need: float
    minimum_order_quantity: float | None
    lot_multiple: float | None
    position: float
    reorder_point: float
    order_up_to: float
    below_reorder_point: bool
    stockout_on: date | None
    reason: RejectionReason | None
    decided_at: datetime | None
    decided_by: str | None
    release_id: UUID | None


@dataclass(frozen=True, slots=True)
class Seen:
    """A suggestion as the caller saw it."""

    id: UUID
    revision: int


@dataclass(frozen=True, slots=True)
class Release:
    id: UUID
    kind: Kind  # of all its lines
    created_at: datetime
    created_by: str
    lines: int
