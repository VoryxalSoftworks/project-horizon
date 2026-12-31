"""The routes of the supply network (issue #127, 06-inventory-optimization §6, 09-api-design §4). Keep handlers thin.

Any role reads it. `inventory_policies.manage` saves it, as it saves the lead times."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import Depends, Path
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.inventory.application import supply_network as service
from horizon.modules.inventory.domain.errors import (
    InvalidSupplyNetwork,
    SupplyNetworkConflict,
    SupplyNetworkNotFound,
    UnknownItemLocations,
)
from horizon.modules.inventory.domain.supply_network import (
    MAX_LIMIT_DAYS,
    MAX_LOCATIONS,
    Limit,
    NetworkVersion,
    SuppliedLocation,
    SupplyNetwork,
)

READ = Depends(require_permission(Permission.DATA_READ))
Code = Annotated[str, Field(min_length=1, max_length=64)]
# As the codes of a file: no whitespace around it, and no NUL.
Unit = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\s\x00](?:[^\x00]*[^\s\x00])?$")]
VersionNumber = Annotated[int, Path(ge=1, le=2**31 - 1)]

router = api_router(tags=["inventory"])


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LimitBody(_Model):
    """The most that may be sent in some days: transfers accepted in them, today included, and new ones."""

    quantity: float = Field(gt=0, le=1e15, allow_inf_nan=False, description="In `unit`")
    days: int = Field(ge=1, le=MAX_LIMIT_DAYS)
    unit: Unit | None = Field(
        default=None,
        description="A unit of measure, for example KG, M3 or PAL: each item counts by its own unit or by its row of "
        "the dataset `unit_conversions`, and one without either gets no transfer under the limit. Without a unit the "
        "items' own units are added up",
    )

    @classmethod
    def of(cls, limit: Limit | None) -> LimitBody | None:
        return None if limit is None else cls(quantity=limit.quantity, days=limit.days, unit=limit.unit)

    def limit(self) -> Limit:
        return Limit(self.quantity, self.days, self.unit)


class SuppliedLocationBody(_Model):
    location_code: Code
    source_location_code: Code | None = Field(
        default=None,
        description="The location of the network that supplies it; without one it buys from suppliers. The dataset "
        "`item_locations` may name another one for an item",
    )
    supply_limit: LimitBody | None = Field(default=None, description="Of what it gets from its source")
    shipping_limit: LimitBody | None = Field(default=None, description="Of all that it sends to other locations")
    sells_directly: bool = Field(
        default=True,
        description="Whether its demand in a plan is its own sales. False when its history records what it sends to "
        "the locations it supplies: their demand is counted, and its own would count the same goods again",
    )

    @classmethod
    def of(cls, one: SuppliedLocation) -> SuppliedLocationBody:
        return cls(
            location_code=one.location_code,
            source_location_code=one.source_location_code,
            supply_limit=LimitBody.of(one.supply_limit),
            shipping_limit=LimitBody.of(one.shipping_limit),
            sells_directly=one.sells_directly,
        )

    def location(self) -> SuppliedLocation:
        return SuppliedLocation(
            self.location_code,
            self.source_location_code,
            None if self.supply_limit is None else self.supply_limit.limit(),
            None if self.shipping_limit is None else self.shipping_limit.limit(),
            self.sells_directly,
        )


class SupplyNetworkIn(_Model):
    base_version: int = Field(ge=0, le=2**31 - 1, description="The version this one was made from; 0 for the first")
    locations: list[SuppliedLocationBody] = Field(
        max_length=MAX_LOCATIONS, description="The whole network. Without any, everything is bought from suppliers"
    )


class SupplyNetworkOut(_Model):
    version: int = Field(description="0 until one is saved")
    created_at: datetime | None
    created_by: str | None
    locations: list[SuppliedLocationBody]

    @classmethod
    def of(cls, network: SupplyNetwork) -> SupplyNetworkOut:
        return cls(
            version=network.version,
            created_at=network.created_at,
            created_by=network.created_by,
            locations=[SuppliedLocationBody.of(one) for one in network.locations],
        )


class NetworkVersionOut(_Model):
    version: int
    created_at: datetime
    created_by: str
    locations: int = Field(description="How many it has")

    @classmethod
    def of(cls, one: NetworkVersion) -> NetworkVersionOut:
        return cls(version=one.version, created_at=one.created_at, created_by=one.created_by, locations=one.locations)


@router.get("/inventory/supply-network", dependencies=[READ])
@raises()
async def read_supply_network(identity: Identity, database: Database) -> SupplyNetworkOut:
    """Which location supplies which: the last version, or version 0 without locations."""
    return SupplyNetworkOut.of(await service.get_network(database, identity.tenant))


@router.put(
    "/inventory/supply-network", dependencies=[Depends(require_permission(Permission.INVENTORY_POLICIES_MANAGE))]
)
@audited("supply_network.changed")
@raises(InvalidSupplyNetwork, UnknownItemLocations, SupplyNetworkConflict)
async def save_supply_network(
    body: SupplyNetworkIn, identity: Identity, actor: Caller, database: Database
) -> SupplyNetworkOut:
    """Replace the whole network. Each save is a new version, and one that changes nothing adds none. It counts in the
    purchase calculations that start from now on. At most 5 levels, without cycles, and each location once."""
    locations = [one.location() for one in body.locations]
    return SupplyNetworkOut.of(
        await service.save_network(database, identity.tenant, locations, base_version=body.base_version, actor=actor)
    )


@router.get("/inventory/supply-network/versions", dependencies=[READ])
@raises()
async def list_supply_network_versions(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[NetworkVersionOut]:
    """The newest first."""
    found, cursor = await service.list_versions(database, identity.tenant, page)
    return CursorPage(items=[NetworkVersionOut.of(one) for one in found], next_cursor=cursor)


@router.get("/inventory/supply-network/versions/{version}", dependencies=[READ])
@raises(SupplyNetworkNotFound)
async def read_supply_network_version(
    version: VersionNumber, identity: Identity, database: Database
) -> SupplyNetworkOut:
    """One version, whole. A calculation says which one it used."""
    return SupplyNetworkOut.of(await service.get_network(database, identity.tenant, version))
