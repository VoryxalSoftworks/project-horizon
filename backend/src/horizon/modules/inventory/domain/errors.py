"""Typed errors of the inventory module. Raise them instead of returning error codes."""

from horizon.core.errors import HorizonError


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
