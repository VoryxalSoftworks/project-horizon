"""`catalog.item_locations`: every version of how a tenant's items are replenished at its locations."""

from __future__ import annotations

from horizon.core.canonical.contracts import ITEM_LOCATIONS
from horizon.modules.catalog.infrastructure.versioned_dataset import VersionedDataset

item_locations = VersionedDataset(ITEM_LOCATIONS)
