"""Which location supplies which (06-inventory-optimization §6, issue #127). Pure: no I/O, and no numpy, since the API
imports it.

A network is saved whole and each save is a version, which never changes. One without locations is none: everything is
bought from suppliers.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from horizon.modules.inventory.domain.errors import InvalidSupplyNetwork

MAX_LOCATIONS = 5_000
MAX_LEVELS = 5  # a national centre, regional and local ones, and stores leave one to spare
MAX_LIMIT_DAYS = 28
SHOWN_CODES = 10  # codes that a refusal names


@dataclass(frozen=True, slots=True)
class Limit:
    quantity: float  # the most that is sent
    days: int  # within so many days, today included
    unit: str | None = None  # of `quantity`; None: the items' own units, added up


@dataclass(frozen=True, slots=True)
class SuppliedLocation:
    location_code: str
    source_location_code: str | None = None  # None: it buys from suppliers
    supply_limit: Limit | None = None  # what it gets from its source
    shipping_limit: Limit | None = None  # what it sends to all the others
    sells_directly: bool = True  # False: its demand in the plan is what it sends


@dataclass(frozen=True, slots=True)
class SupplyNetwork:
    version: int  # 0: never saved
    created_at: datetime | None
    created_by: str | None
    locations: tuple[SuppliedLocation, ...]


@dataclass(frozen=True, slots=True)
class NetworkVersion:
    version: int
    created_at: datetime
    created_by: str
    locations: int


def check_network(locations: Sequence[SuppliedLocation]) -> None:
    """Raises `InvalidSupplyNetwork` unless each location is there once, and following the sources from each one ends,
    within `MAX_LEVELS`, at one that buys from suppliers."""
    source = {one.location_code: one.source_location_code for one in locations}
    if len(source) < len(locations):
        given = Counter(one.location_code for one in locations)
        twice = [code for code, times in given.items() if times > 1]
        raise InvalidSupplyNetwork(f"a location has one source, and is given once: {_shown(twice)}")
    if missing := [code for code in source.values() if code is not None and code not in source]:
        raise InvalidSupplyNetwork(f"a source is a location of the network too: {_shown(missing)}")
    if aimless := [
        one.location_code for one in locations if one.supply_limit is not None and one.source_location_code is None
    ]:
        raise InvalidSupplyNetwork(f"a supply limit is of a location with a source: {_shown(aimless)}")
    level: dict[str, int] = {}
    for start in source:
        path: dict[str, None] = {}  # in order, and quick to look in
        code: str | None = start
        while code is not None and code not in level:
            if code in path:
                around = list(path)
                raise InvalidSupplyNetwork(f"these supply each other: {_shown(around[around.index(code) :])}")
            path[code] = None
            code = source[code]
        above = 0 if code is None else level[code]
        for depth, one in enumerate(reversed(path), start=above + 1):
            level[one] = depth
    if deep := [code for code, depth in level.items() if depth > MAX_LEVELS]:
        raise InvalidSupplyNetwork(f"a network has at most {MAX_LEVELS} levels, and these are below: {_shown(deep)}")


def _shown(codes: Sequence[str]) -> str:
    each = sorted(set(codes))
    return ", ".join(each[:SHOWN_CODES]) + (f" and {len(each) - SHOWN_CODES} more" if len(each) > SHOWN_CODES else "")
