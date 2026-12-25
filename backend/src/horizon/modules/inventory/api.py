"""Public interface of the inventory module, the only file other modules may import (repository-structure §2).

Every forecast run segments its item-locations by value share (ABC) and forecastability (XYZ), and gives each the
default service level of its segment (issue #111): `compute_activities` runs that step on forecasting's compute queue,
and `read_segments` reads a run's result. `get_settings` gives the tenant's limits and service levels.

It needs the `ml` dependency group, which the API's image does not have: the API imports
`horizon.modules.inventory.http.router` directly.
"""

from collections.abc import Callable, Sequence
from typing import Any

from horizon.modules.forecasting.api import WorkerResources
from horizon.modules.inventory.application.segments import SEGMENTS, SEGMENTS_SCHEMA, read_segments, segment_run
from horizon.modules.inventory.application.settings import get_settings
from horizon.modules.inventory.domain.errors import InvalidSegmentationSettings, InventoryError
from horizon.modules.inventory.domain.segmentation import SegmentationSettings
from horizon.modules.inventory.workflows.activities import InventoryActivities


def compute_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The module's step of a forecast run, for the workers of forecasting's compute queue."""
    return (InventoryActivities(resources.unit_of_work, resources.storage).segment,)


__all__ = [
    "SEGMENTS",
    "SEGMENTS_SCHEMA",
    "InvalidSegmentationSettings",
    "InventoryActivities",
    "InventoryError",
    "SegmentationSettings",
    "compute_activities",
    "get_settings",
    "read_segments",
    "segment_run",
]
