"""Which kind of demand a number of a plan is of (issue #427, 01-domain-model §2.2). A tenant's file may bring several:
the orders and the shipments of an item are two views of the same demand, and their sum is none. Pure."""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum

from horizon.modules.planning.domain.errors import DemandTypeRequired, InvalidGridQuery


class DemandType(StrEnum):
    """As in the canonical demand history (`horizon.core.canonical`)."""

    ORDER = "order"
    SHIPMENT = "shipment"
    INVOICE = "invoice"
    POS = "pos"


def demand_type_of(types: Sequence[DemandType], asked: DemandType | None) -> DemandType | None:
    """The type to use of those the plan's run has: the one asked for, or the only one; None for a run without types.
    Raises DemandTypeRequired when there are several and none was named, and InvalidGridQuery for one that the run
    does not have."""
    names = ", ".join(one.value for one in types)
    if asked is None:
        if len(types) > 1:
            raise DemandTypeRequired(f"the plan has several demand types, which never add up. Name one: {names}")
        return types[0] if types else None
    if asked not in types:
        raise InvalidGridQuery(f"the plan has no {asked.value} demand, but {names or 'demand without a type'}")
    return asked
