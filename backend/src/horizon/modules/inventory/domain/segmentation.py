"""How a tenant segments its item-locations, and each segment's service level (06-inventory-optimization §5)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from types import MappingProxyType

from horizon.modules.inventory.domain.errors import InvalidSegmentationSettings

SEGMENTS = tuple(abc + xyz for abc in "ABC" for xyz in "XYZ")
# AX and CZ are the examples of 06 §5; the others lie between, lower with less value and less forecastability.
DEFAULT_SERVICE_LEVELS: Mapping[str, float] = MappingProxyType(
    {
        **{"AX": 0.98, "AY": 0.97, "AZ": 0.95},
        **{"BX": 0.96, "BY": 0.95, "BZ": 0.92},
        **{"CX": 0.92, "CY": 0.90, "CZ": 0.85},
    }
)


@dataclass(frozen=True, slots=True)
class SegmentationSettings:
    """Raises `InvalidSegmentationSettings` unless 0 < A < B < 1, 0 < X < Y and each segment has a level inside
    0 to 1: no stock covers all demand."""

    a_share: float = 0.80  # of the total value: A up to here
    b_share: float = 0.95  # B up to here, C after it
    x_limit: float = 0.50  # coefficient of variation: X up to here
    y_limit: float = 1.00  # Y up to here, Z above it
    service_levels: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_SERVICE_LEVELS))

    def __post_init__(self) -> None:
        if not all(low < high for low, high in pairwise((0.0, self.a_share, self.b_share, 1.0))):
            raise InvalidSegmentationSettings("the shares must be in order: 0 < a_share < b_share < 1")
        if not all(low < high for low, high in pairwise((0.0, self.x_limit, self.y_limit, float("inf")))):
            raise InvalidSegmentationSettings("the limits must be in order: 0 < x_limit < y_limit")
        if set(self.service_levels) != set(SEGMENTS):
            raise InvalidSegmentationSettings(f"service_levels needs exactly {', '.join(SEGMENTS)}")
        if not all(0 < level < 1 for level in self.service_levels.values()):
            raise InvalidSegmentationSettings("a service level is above 0 and below 1")
