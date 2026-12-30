"""Typed errors of the inventory module. Raise them instead of returning error codes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from horizon.core.errors import HorizonError

if TYPE_CHECKING:
    from horizon.modules.inventory.domain.recommendations import Recommendation


class InventoryError(HorizonError):
    """Base of every inventory error; subclasses set a stable `code`."""

    code = "inventory_error"
    status = 400
    title = "Inventory request rejected"


class InvalidSegmentationSettings(InventoryError):
    """The limits or the service levels do not make nine segments."""

    code = "invalid_segmentation_settings"
    status = 422
    title = "Invalid segmentation settings"


class InvalidInventoryPolicy(InventoryError):
    """A time or a service level out of range, or an item-location given twice."""

    code = "invalid_inventory_policy"
    status = 422
    title = "Invalid inventory policy"


class UnknownItemLocations(InventoryError):
    """A policy names items or locations that master data does not have."""

    code = "unknown_item_locations"
    status = 422
    title = "Unknown items or locations"


class InvalidSupplyNetwork(InventoryError):
    """A location given twice, a source that is not in the network, a cycle, or more levels than a network may have."""

    code = "invalid_supply_network"
    status = 422
    title = "Invalid supply network"


class SupplyNetworkConflict(InventoryError):
    """The network was made from a version that is no longer the newest."""

    code = "supply_network_conflict"
    status = 409
    title = "Supply network changed meanwhile"


class SupplyNetworkNotFound(InventoryError):
    code = "supply_network_not_found"
    status = 404
    title = "Supply network version not found"


class InvalidOrderQuantity(InventoryError):
    """Not above zero, below the minimum order quantity, not a whole number of lots, or a transfer above what was
    suggested."""

    code = "invalid_order_quantity"
    status = 422
    title = "Invalid order quantity"


class PlanWithoutLocations(InventoryError):
    """The plan is not by location, and an order needs one."""

    code = "plan_without_locations"
    status = 409
    title = "Plan without locations"


class CalculationRunning(InventoryError):
    """The tenant's calculation before this one has not ended."""

    code = "calculation_running"
    status = 409
    title = "Calculation running"


class CalculationNotFound(InventoryError):
    code = "calculation_not_found"
    status = 404
    title = "Calculation not found"


class BalancesOld(InventoryError):
    """The newest stock balances are too old to buy from."""

    code = "inventory_balances_old"
    status = 409
    title = "Old inventory balances"


class RecommendationNotFound(InventoryError):
    """Nor one of an old calculation that nobody decided on: those are deleted."""

    code = "recommendation_not_found"
    status = 404
    title = "Recommendation not found"


class RecommendationChanged(InventoryError):
    """A suggestion has expired, or was changed since the caller saw it. Nothing was changed."""

    code = "recommendation_changed"
    status = 409
    title = "Recommendation changed"

    def __init__(self, message: str, *, changed: Sequence[Recommendation]) -> None:
        super().__init__(message)
        self.changed = tuple(changed)  # those that are not as the caller saw them, as they are now


class NothingToRelease(InventoryError):
    code = "nothing_to_release"
    status = 409
    title = "Nothing to release"


class ReleaseNotFound(InventoryError):
    code = "release_not_found"
    status = 404
    title = "Purchase release not found"


class InvalidSimulation(InventoryError):
    """A policy that changes nothing, two with one name, or a value out of range."""

    code = "invalid_simulation"
    status = 422
    title = "Invalid policy simulation"


class SimulationRunning(InventoryError):
    """The tenant's simulation before this one has not ended."""

    code = "simulation_running"
    status = 409
    title = "Policy simulation running"


class SimulationNotFound(InventoryError):
    code = "simulation_not_found"
    status = 404
    title = "Policy simulation not found"


class SimulationTooLarge(InventoryError):
    """More item-locations than one simulation takes. Fewer segments, or one location, make it smaller."""

    code = "simulation_too_large"
    status = 422
    title = "Policy simulation too large"
