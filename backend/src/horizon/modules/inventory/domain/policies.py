"""What an item-location's stock is planned for, as the tenant sets it (06-inventory-optimization §2 to §5)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

from horizon.core.canonical.contracts import MAX_DAYS
from horizon.modules.inventory.domain.errors import InvalidInventoryPolicy

REVIEW_DAYS = 7.0  # weekly ordering, the usual one (§3), until the tenant sets its own


@dataclass(frozen=True, slots=True)
class PolicyValues:
    """Each may be None: an item-location then takes its master data's, else the tenant's default, and its segment's
    service level. Raises `InvalidInventoryPolicy` for a time below zero or above ten years, and a service level not
    inside 0 to 1."""

    lead_time_days: float | None = None
    lead_time_deviation_days: float | None = None  # its standard deviation
    review_days: float | None = None  # 0: orders at any time, when the stock is down to the reorder point
    service_level: float | None = None  # of an item-location only: the defaults are by segment

    def __post_init__(self) -> None:
        for name in ("lead_time_days", "lead_time_deviation_days", "review_days"):
            days = getattr(self, name)
            if days is not None and not 0 <= days <= MAX_DAYS:  # NaN too
                raise InvalidInventoryPolicy(f"{name} is from 0 to {MAX_DAYS:g}")
        level = self.service_level
        if level is not None and not (math.isfinite(level) and 0 < level < 1):
            raise InvalidInventoryPolicy("a service level is above 0 and below 1")


NOTHING = PolicyValues()


@dataclass(frozen=True, slots=True)
class ItemLocation:
    item_code: str
    location_code: str | None = None  # None where the demand has no locations


@dataclass(frozen=True, slots=True)
class ItemLocationPolicy:
    of: ItemLocation
    values: PolicyValues


@dataclass(frozen=True, slots=True)
class PolicySet:
    """All that a tenant set, as a run uses it: an item-location's own values first, then its master data, then the
    defaults."""

    defaults: PolicyValues
    own: tuple[ItemLocationPolicy, ...]
    loaded: Mapping[ItemLocation, PolicyValues] = field(default_factory=dict)  # its master data
