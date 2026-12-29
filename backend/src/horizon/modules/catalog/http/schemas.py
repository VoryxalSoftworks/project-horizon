"""Request and response bodies of the catalog's routes. The rules of the values are the canonical contracts', which
the service checks; these models say the shape."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from horizon.modules.catalog.application.entities import MONEY
from horizon.modules.catalog.domain.entities import EntityRecord, EntityVersion
from horizon.modules.catalog.domain.hierarchy_versions import HierarchyVersion, Leaf, Level, Node

Hierarchy = Literal["product", "location", "customer", "channel"]
Code = Annotated[str, Field(min_length=1, max_length=64, description="The code in the source system")]
Text = Annotated[str, Field(min_length=1, pattern=r"^[^\x00]*$")]  # PostgreSQL text holds no NUL


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Money(_Model):
    """An amount in the tenant's currency."""

    amount: str = Field(max_length=400, pattern=r"^[0-9]+(\.[0-9]+)?$", examples=["12.50"])

    @classmethod
    def of(cls, value: float) -> Self:
        return cls(amount=format(Decimal(repr(value)), "f"))


class EntityValues(_Model):
    """What a change replaces: everything but the code. A field left out is emptied."""

    attributes: dict[str, JsonValue] = Field(default_factory=dict, description="Any further attributes")

    def row(self) -> dict[str, object]:
        """The values as one row of the dataset's contract."""
        row: dict[str, object] = self.model_dump(exclude={"attributes", *MONEY})
        for name in MONEY:
            if name in type(self).model_fields:
                money: Money | None = getattr(self, name)
                row[name] = None if money is None else float(money.amount)
        return {**row, "attributes": json.dumps(self.attributes)}


class ItemValues(EntityValues):
    description: Text
    uom: Code = Field(description="Unit of measure of quantities, for example UN, CX, KG")
    unit_cost: Money | None = None
    unit_price: Money | None = None
    lifecycle_status: Literal["active", "discontinued"] = Field("active", description="Whether it is still sold")
    launch_date: date | None = Field(None, description="First day the item is sold")
    end_date: date | None = Field(None, description="Last day the item is sold")


class LocationValues(EntityValues):
    name: Text
    location_type: Literal["plant", "dc", "store", "virtual"]
    region: Text | None = None
    state: str | None = Field(None, max_length=2, description="Brazilian state (UF), for its state holidays")
    municipality_code: str | None = Field(None, max_length=7, description="IBGE code, for its municipal holidays")


class CustomerValues(EntityValues):
    name: Text
    segment: Text | None = None
    region: Text | None = None


class ChannelValues(EntityValues):
    name: Text


class ItemIn(ItemValues):
    item_code: Code


class LocationIn(LocationValues):
    location_code: Code


class CustomerIn(CustomerValues):
    customer_code: Code


class ChannelIn(ChannelValues):
    channel_code: Code


class CreatedOut(_Model):
    id: UUID


class EntityOut(_Model):
    id: UUID
    attributes: dict[str, Any]
    active: bool = Field(description="False once it was made inactive, or a full load left it out")
    placeholder: bool = Field(description="Made for a code that a fact named and master data did not have")
    valid_from: datetime = Field(description="When these values became valid")

    @classmethod
    def of(cls, record: EntityRecord) -> Self:
        return cls(**_fields(record))


class VersionOut(EntityOut):
    valid_to: datetime | None = Field(description="When the next version replaced it; null for the current one")
    batch_id: UUID | None = Field(description="The load that made it; null for a change through the API")

    @classmethod
    def of_version(cls, version: EntityVersion) -> Self:
        return cls(**_fields(version.record), valid_to=version.valid_to, batch_id=version.batch_id)


def _fields(record: EntityRecord) -> dict[str, Any]:
    values: dict[str, Any] = dict(record.values)
    for name in MONEY:
        if values.get(name) is not None:
            values[name] = Money.of(values[name])
    return {
        **values,
        "id": record.id,
        "active": record.active,
        "placeholder": record.placeholder,
        "valid_from": record.valid_from,
    }


class _Item(_Model):
    item_code: str
    description: str
    uom: str
    unit_cost: Money | None = Field(description="Null when it is not known, or the item is outside your data scope")
    unit_price: Money | None = Field(description="Null when it is not known, or the item is outside your data scope")
    lifecycle_status: str
    launch_date: date | None
    end_date: date | None


class _Location(_Model):
    location_code: str
    name: str
    location_type: str
    region: str | None
    state: str | None
    municipality_code: str | None


class _Customer(_Model):
    customer_code: str
    name: str
    segment: str | None
    region: str | None


class _Channel(_Model):
    channel_code: str
    name: str


class ItemOut(EntityOut, _Item): ...


class ItemVersionOut(VersionOut, _Item): ...


class LocationOut(EntityOut, _Location): ...


class LocationVersionOut(VersionOut, _Location): ...


class CustomerOut(EntityOut, _Customer): ...


class CustomerVersionOut(VersionOut, _Customer): ...


class ChannelOut(EntityOut, _Channel): ...


class ChannelVersionOut(VersionOut, _Channel): ...


class LevelModel(_Model):
    level: int = Field(ge=1, le=8, description="1 is the item, location, customer or channel itself")
    name: Text


class NodeModel(_Model):
    node_code: Code
    name: Text
    level: int = Field(ge=2, le=8)
    parent_code: Code | None = Field(None, description="The node one level up; null at the top level")

    @classmethod
    def of(cls, node: Node) -> Self:
        return cls(node_code=node.node_code, name=node.name, level=node.level, parent_code=node.parent_code)


class LeafModel(_Model):
    member_code: Code = Field(description="The item, location, customer or channel code")
    node_code: Code = Field(description="Its level-2 node")

    @classmethod
    def of(cls, leaf: Leaf) -> Self:
        return cls(member_code=leaf.member_code, node_code=leaf.node_code)


class TreeIn(_Model):
    """A whole hierarchy. Every node's parent is one level up, and every leaf is under a level-2 node."""

    base_version: int = Field(ge=0, le=2**31 - 1, description="The version this tree was made from; 0 for the first")
    levels: list[LevelModel] = Field(min_length=2, max_length=8)
    nodes: list[NodeModel]
    leaves: list[LeafModel]


class AddedVersionOut(_Model):
    hierarchy: Hierarchy
    version: int


class HierarchyVersionOut(_Model):
    hierarchy: str
    version: int
    created_at: datetime

    @classmethod
    def of(cls, version: HierarchyVersion) -> Self:
        return cls(hierarchy=version.hierarchy, version=version.version, created_at=version.created_at)


class HierarchyVersionDetailOut(HierarchyVersionOut):
    levels: list[LevelModel]

    @classmethod
    def of_levels(cls, version: HierarchyVersion, levels: list[Level]) -> Self:
        return cls(
            hierarchy=version.hierarchy,
            version=version.version,
            created_at=version.created_at,
            levels=[LevelModel(level=level.level, name=level.name) for level in levels],
        )
