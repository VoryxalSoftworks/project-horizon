"""Public interface of the inventory module, the only file other modules may import (repository-structure §2).

Every forecast run segments its item-locations by value share (ABC) and forecastability (XYZ), and gives each the
default service level of its segment (issue #111): `compute_activities` runs that step on forecasting's compute queue,
and `read_segments` reads a run's result. `get_settings` gives the tenant's limits and service levels.

The same step then computes the safety stock, reorder point and order-up-to level of each (issue #33), from the run's
forecast and what the tenant set with `save_policies`: `read_run_policies` reads them.

Purchases (issue #46): `ReplenishmentWorkflow` works out what to buy, on the projection queue
(`replenishment_activities`), and `read_release_rows` gives the lines of a release to its export. A calculation also starts
by itself (issue #553): the outbox's worker imports `application.automatic` for its consumers, and the scheduler
`workflows.automatic_starter`, both directly, as the API does the router. `URGENT_TOPIC` is what a calculation tells.

Policy simulations (issue #128): `PolicySimulationWorkflow`, on forecasting's queue, replays a run's demand on the
compute queue and compares policies before one is saved.

It needs the `ml` dependency group, which the API's image does not have: the API imports
`horizon.modules.inventory.http.router` directly.
"""

from collections.abc import Callable, Sequence
from typing import Any

from horizon.core.clickhouse import Serving
from horizon.modules.forecasting.api import WorkerResources
from horizon.modules.inventory.application.levels import (
    POLICIES,
    POLICIES_SCHEMA,
    compute_levels,
    read_run_policies,
)
from horizon.modules.inventory.application.recommendations import read_release_rows
from horizon.modules.inventory.application.segments import SEGMENTS, SEGMENTS_SCHEMA, read_segments, segment_run
from horizon.modules.inventory.application.settings import get_settings
from horizon.modules.inventory.domain.automatic import URGENT_TOPIC
from horizon.modules.inventory.domain.errors import InvalidSegmentationSettings, InventoryError
from horizon.modules.inventory.domain.segmentation import SegmentationSettings
from horizon.modules.inventory.workflows.activities import InventoryActivities
from horizon.modules.inventory.workflows.replenishment import ReplenishmentWorkflow
from horizon.modules.inventory.workflows.replenishment_activities import ReplenishmentActivities
from horizon.modules.inventory.workflows.simulation import PolicySimulationWorkflow
from horizon.modules.inventory.workflows.simulation_activities import SimulationActivities


def compute_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The module's step of a forecast run and the replay of a policy simulation, for the workers of forecasting's
    compute queue."""
    segment = InventoryActivities(resources.unit_of_work, resources.storage).segment
    return (segment, SimulationActivities(resources.unit_of_work, resources.storage).run)


def simulation_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The small step of `PolicySimulationWorkflow`, for the workers of forecasting's queue."""
    return (SimulationActivities(resources.unit_of_work, resources.storage).fail,)


def replenishment_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The activities of `ReplenishmentWorkflow`, for the workers that hold ClickHouse."""
    if resources.clickhouse is None or resources.identities is None:
        raise RuntimeError("purchase calculations need ClickHouse: set HORIZON_CH_URL and HORIZON_CH_KEY")
    made = ReplenishmentActivities(resources.unit_of_work, Serving(resources.clickhouse, resources.identities))
    return (made.calculate, made.fail)


__all__ = [
    "POLICIES",
    "POLICIES_SCHEMA",
    "SEGMENTS",
    "SEGMENTS_SCHEMA",
    "URGENT_TOPIC",
    "InvalidSegmentationSettings",
    "InventoryActivities",
    "InventoryError",
    "PolicySimulationWorkflow",
    "ReplenishmentActivities",
    "ReplenishmentWorkflow",
    "SegmentationSettings",
    "SimulationActivities",
    "compute_activities",
    "compute_levels",
    "get_settings",
    "read_release_rows",
    "read_run_policies",
    "read_segments",
    "replenishment_activities",
    "segment_run",
    "simulation_activities",
]
