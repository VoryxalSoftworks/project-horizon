"""A simulation of inventory policies (06-inventory-optimization §7, issue #128).

It replays recorded demand under the policy of a run and under others, and puts them side by side. Nothing that the
tenant set changes. Pure: no I/O, and no numpy, since the API imports it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from horizon.modules.inventory.domain.errors import InvalidInventoryPolicy, InvalidSimulation
from horizon.modules.inventory.domain.policies import PolicyValues
from horizon.modules.inventory.domain.segmentation import SEGMENTS

CURRENT = "current"  # the policy that the run has
MAX_CHANGES = 3  # policies compared with it
MAX_ITEM_LOCATIONS = 50_000  # of one simulation


class SimulationStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Scope:
    """Which item-locations of the run: those that fit all that is given."""

    segments: tuple[str, ...] = ()
    location_code: str | None = None
    item_code: str | None = None

    def __post_init__(self) -> None:
        if unknown := set(self.segments) - set(SEGMENTS):
            raise InvalidSimulation(f"unknown segments: {', '.join(sorted(unknown))}")


@dataclass(frozen=True, slots=True)
class PolicyChange:
    """A policy, as what it changes in the current one, for every item-location of the scope. None changes nothing."""

    name: str
    service_levels: Mapping[str, float] = field(default_factory=dict)  # by segment
    lead_time_days: float | None = None
    lead_time_deviation_days: float | None = None
    review_days: float | None = None

    def __post_init__(self) -> None:
        if unknown := set(self.service_levels) - set(SEGMENTS):
            raise InvalidSimulation(f"unknown segments: {', '.join(sorted(unknown))}")
        times = (self.lead_time_days, self.lead_time_deviation_days, self.review_days)
        try:
            PolicyValues(*times)
            for level in self.service_levels.values():
                PolicyValues(service_level=level)
        except InvalidInventoryPolicy as error:
            raise InvalidSimulation(str(error)) from None
        if not self.service_levels and all(value is None for value in times):
            raise InvalidSimulation(f"the policy {self.name} changes nothing")


def check_changes(changes: Sequence[PolicyChange]) -> None:
    """Raises `InvalidSimulation` for none, too many, or two that a reader could not tell apart."""
    if not 1 <= len(changes) <= MAX_CHANGES:
        raise InvalidSimulation(f"a simulation compares 1 to {MAX_CHANGES} policies with the current one")
    names = [CURRENT, *(change.name for change in changes)]
    if len(set(names)) < len(names):
        raise InvalidSimulation(f"each policy has a name of its own, and not {CURRENT}")


@dataclass(frozen=True, slots=True)
class PolicyResult:
    """What a policy did to a group of item-locations. None where there is nothing to divide by."""

    name: str
    cycle_service_level: float | None  # share of the cycles between two receipts without demand left waiting
    fill_rate: float | None  # share of the demand, at cost, served on its day
    average_inventory_value: float | None
    average_inventory_quantity: float | None  # of a single item-location: units of different items do not add up
    orders: int
    stockout_days: int  # days that ended with demand waiting, added up over the item-locations


@dataclass(frozen=True, slots=True)
class GroupResult:
    segment: str | None  # None: all of them
    item_locations: int
    unpriced: int  # of them, without a unit cost: not in the fill rate nor in the value
    policies: tuple[PolicyResult, ...]  # the current one first, then in the order asked


@dataclass(frozen=True, slots=True, kw_only=True)
class SimulationSummary:
    """A simulation without what it found."""

    id: UUID
    run_id: UUID
    scope: Scope
    changes: tuple[PolicyChange, ...]
    status: SimulationStatus
    error_code: str | None
    created_at: datetime
    created_by: str
    finished_at: datetime | None


@dataclass(frozen=True, slots=True, kw_only=True)
class Simulation(SimulationSummary):
    skipped: dict[str, int] | None  # the item-locations of the scope that were left out, by reason
    groups: tuple[GroupResult, ...] | None
