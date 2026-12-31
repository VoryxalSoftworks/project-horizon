"""The supply network of a calculation (06-inventory-optimization §6, issue #127): the worker's side.

It reads the network once, adds to each block of items the centres that the run does not have, finds the source of each
item-location, and applies the limits, which cross items, after the last block. The numbers are `distribution`'s.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.modules.catalog import api as catalog
from horizon.modules.inventory.application.blocks import KEYS, as_text, between, number, place_of
from horizon.modules.inventory.application.distribution import (
    BY_CENTRE,
    BY_ROUTE,
    NONE,
    OUTSIDE,
    Ints,
    Tree,
    tree,
    within_limits,
)
from horizon.modules.inventory.application.replenishment import rounded_up
from horizon.modules.inventory.application.units import Units
from horizon.modules.inventory.domain.policies import REVIEW_DAYS, PolicyValues
from horizon.modules.inventory.domain.recommendations import LimitedBy
from horizon.modules.inventory.domain.supply_network import MAX_LIMIT_DAYS, SupplyNetwork
from horizon.modules.inventory.infrastructure import policies_table, supply_network_table
from horizon.modules.inventory.infrastructure import recommendations_table as table

NO_LEAD_TIME = "no_lead_time"  # as the run says it
# Why a transfer that a limit touches is not proposed.
OVER_CAPACITY, NO_CONVERSION, NOT_COUNTABLE = "over_capacity", "no_unit_conversion", "limit_not_countable"
_UNCONVERTED: list[pa.Field[pa.DataType]] = [pa.field("item_code", pa.string()), pa.field("unit", pa.string())]
UNCONVERTED = pa.schema(_UNCONVERTED)
_TIMES = ["lead_time_days", "review_days"]


@dataclass(frozen=True, slots=True)
class Room:
    """What a limit leaves for this calculation."""

    source: str
    location: str | None  # None: of all that the source sends
    quantity: float | None  # None: what was accepted cannot be counted, so it leaves nothing
    unit: str | None = None  # of the quantity; None: the items' own


@dataclass(frozen=True, slots=True)
class Limited:
    """What the limits make of the transfers that they touch."""

    transfers: pa.Table
    skipped: Counter[str]
    unconverted: pa.Table  # item_code and unit, each pair once


@dataclass(frozen=True, slots=True)
class Network:
    version: int
    codes: pa.Array[Any]  # of its locations; a location's number is its place here
    source: Ints  # the number of each one's source, or `NONE`
    sells: npt.NDArray[np.bool_]
    exceptions: pa.Table  # item_code, location_code, source_location_code: where an item has another source
    own_times: pa.Table  # item_code, location_code and `_TIMES` of the centres: what the tenant set
    loaded_times: pa.Table  # and what master data has
    defaults: PolicyValues
    rooms: tuple[Room, ...]
    units: Units
    unconverted: pa.Table  # as `Limited` has: of what was accepted

    @property
    def by_item(self) -> list[str]:
        """The locations of which what they send is counted item by item."""
        return sorted({room.source for room in self.rooms if room.unit is not None})


async def read_network(
    connection: AsyncConnection,
    context: TenantContext,
    known: pa.Table,
    *,
    today: date,
    since: datetime,
    before: datetime,
) -> tuple[int | None, Network | None]:
    """The version of the tenant's network, and what a calculation needs of it; None without locations. `known` is
    the item-locations of master data. `since`: what is accepted later is looked at when the calculation ends.
    `before`: the unit conversions are those of then."""
    saved = await supply_network_table.read_network(connection)
    if saved is None or not saved.version:
        return None, None
    if not saved.locations:
        return saved.version, None
    names = [one.location_code for one in saved.locations]
    place = {one.location_code: number for number, one in enumerate(saved.locations)}
    source = np.array([place.get(one.source_location_code or "", NONE) for one in saved.locations], dtype=np.int64)
    exceptions = known.filter(pc.is_valid(known.column("source_location_code")))
    named = {str(code) for code in pc.unique(exceptions.column("source_location_code")).to_pylist()}
    centres = sorted({names[number] for number in source[source >= 0].tolist()} | (named & set(place)))
    own = await policies_table.read_times(connection, centres)
    own_columns: list[Any] = list(zip(*own, strict=True)) or [[], [], [], []]
    kinds = (pa.string(), pa.string(), pa.float64(), pa.float64())
    loaded = known.filter(pc.is_in(known.column("location_code"), value_set=pa.array(centres, pa.string())))
    rooms, days = _limits(saved)
    named_units = sorted({room.unit for room in rooms if room.unit is not None})
    units = Units()
    if named_units:
        units = Units(await catalog.read_unit_factors_in(connection, context, named_units, before=before))
    first = datetime.combine(today - timedelta(days=MAX_LIMIT_DAYS - 1), time(), UTC)
    by_item = [room.source for room in rooms if room.unit is not None]
    sent = await table.sent(connection, by_item, since=first, before=since)
    left, unconverted = less(rooms, sent, units, first=np.datetime64(today) - (days - 1))
    return saved.version, Network(
        version=saved.version,
        codes=pa.array(names, pa.string()),
        source=source,
        sells=np.array([one.sells_directly for one in saved.locations], dtype=bool),
        exceptions=exceptions.select([*KEYS, "source_location_code"]),
        own_times=pa.table(
            [pa.array(list(values), kind) for values, kind in zip(own_columns, kinds, strict=True)], [*KEYS, *_TIMES]
        ),
        loaded_times=loaded.select([*KEYS, *_TIMES]),
        defaults=await policies_table.read_defaults(connection),
        rooms=left,
        units=units,
        unconverted=unconverted,
    )


def placed(network: Network, levels: pa.Table, outside: pa.Table) -> tuple[pa.Table, Tree, npt.NDArray[np.bool_]]:
    """`levels`, the rows of a block of whole items, with a row after them for each centre of its items that the run
    does not have; the place of each row in the network; and whether the demand of each is its own sales. `outside`
    has the balances of what the run does not have."""
    items = pc.unique(levels.column("item_code").combine_chunks())
    first, last = items[0].as_py(), items[-1].as_py()
    here = levels.column("location_code").combine_chunks()
    others = pc.unique(here.filter(pc.invert(pc.is_in(here, value_set=network.codes))))
    codes = pa.concat_arrays([network.codes, others])
    count = len(codes)
    keys = place_of(levels.column("item_code"), items) * count + place_of(here, codes)
    source = _sources(network, items, codes, first, last)
    every, network_tree = tree(source, keys, count)
    added = every[len(keys) :]
    if len(added):
        levels = pa.concat_tables(
            [levels, _centres(network, items.take(added // count), codes.take(added % count), outside, levels.schema)]
        )
    in_network = every % count < len(network.codes)
    sells = np.ones(len(every), dtype=bool)
    sells[in_network] = network.sells[every[in_network] % count]
    return levels, network_tree, sells


def _sources(network: Network, items: pa.Array[Any], codes: pa.Array[Any], first: str, last: str) -> Any:  # noqa: ANN401
    """The source of each key: the item's own, or else the location's."""
    count = len(codes)
    some = network.exceptions.filter(between(network.exceptions.column("item_code"), first, last))
    item, place = place_of(some.column("item_code"), items), place_of(some.column("location_code"), codes)
    named = place_of(some.column("source_location_code"), network.codes)
    own = np.asarray(pc.equal(some.column("source_location_code"), some.column("location_code")).to_numpy(), dtype=bool)
    named = np.where(own, NONE, np.where(named < 0, OUTSIDE, named))
    there = (item >= 0) & (place >= 0)
    of = item[there] * count + place[there]
    order = np.argsort(of)
    of, named = of[order], named[there][order]
    by_location = np.full(count, NONE, dtype=np.int64)
    by_location[: len(network.codes)] = network.source

    def source(keys: Ints) -> Ints:
        found = by_location[keys % count]
        if not len(of):
            return found
        at = np.minimum(np.searchsorted(of, keys), len(of) - 1)
        return np.where(of[at] == keys, named[at], found)

    return source


def _centres(
    network: Network, items: pa.Array[Any], places: pa.Array[Any], outside: pa.Table, schema: pa.Schema
) -> pa.Table:
    """Rows as the run's, of centres without demand of their own: their times are the ones that hold now."""
    rows = pa.table({"item_code": items, "location_code": places, "row": np.arange(len(items))})
    first, last = pc.min(items).as_py(), pc.max(items).as_py()
    for name, times in (("own", network.own_times), ("loaded", network.loaded_times)):
        some = as_text(times.filter(between(times.column("item_code"), first, last)), KEYS)
        rows = rows.join(some.rename_columns([*KEYS, *(f"{name}_{time}" for time in _TIMES)]), KEYS)
    rows = rows.join(as_text(outside, KEYS), KEYS).sort_by("row")

    def time(name: str, otherwise: float | None) -> npt.NDArray[np.float64]:
        own, loaded = number(rows, f"own_{name}"), number(rows, f"loaded_{name}")
        default = getattr(network.defaults, name)
        last_one = otherwise if default is None else default
        return np.where(
            ~np.isnan(own), own, np.where(~np.isnan(loaded), loaded, np.nan if last_one is None else last_one)
        )

    lead = time("lead_time_days", None)
    none = np.isnan(lead)
    made: dict[str, Any] = {
        **{name: rows.column(name).combine_chunks() for name in rows.column_names},
        "lead_time_days": pa.array(lead, from_pandas=True),
        "review_days": pa.array(time("review_days", REVIEW_DAYS)),
        "expected_demand": pa.array(np.zeros(len(lead))),
        "safety_stock": pa.array(np.where(none, np.nan, 0.0), from_pandas=True),
        "uncomputed": pa.array([NO_LEAD_TIME if one else None for one in none.tolist()], pa.string()),
    }
    nothing = pa.nulls(rows.num_rows)
    return pa.table([made.get(field.name, nothing).cast(field.type) for field in schema], schema=schema)


# ---- limits ------------------------------------------------------------------------------------------------ #


def _limits(network: SupplyNetwork) -> tuple[list[Room], Ints]:
    """Every limit whole, and its days."""
    found, days = [], []
    for one in network.locations:
        code, source = one.location_code, one.source_location_code
        if (shipping := one.shipping_limit) is not None:
            found.append(Room(code, None, shipping.quantity, shipping.unit))
            days.append(shipping.days)
        if (supply := one.supply_limit) is not None and source is not None:
            found.append(Room(source, code, supply.quantity, supply.unit))
            days.append(supply.days)
    return found, np.array(days, dtype=np.int64)


def less(
    rooms: Sequence[Room], sent: pa.Table, units: Units, *, first: npt.NDArray[np.datetime64] | None = None
) -> tuple[tuple[Room, ...], pa.Table]:
    """What each limit leaves once `sent`, the transfers accepted since the day `first` of each limit, is taken off it;
    and the items of those whose quantities are unknown in its unit. Such a limit leaves nothing that can be counted."""
    taken, quantity = np.zeros(len(rooms)), number(sent, "quantity")
    day = sent.column("day").to_numpy().astype("datetime64[D]")
    unconverted = []
    for limit in _limits_of(rooms, sent):
        rows = np.flatnonzero(limit >= 0)
        if first is not None:
            rows = rows[day[rows] >= first[limit[rows]]]
        items, names = sent.column("item_code").take(rows), _units_of(rooms, limit[rows])
        factor = units.factors(items, names)
        np.add.at(taken, limit[rows], quantity[rows] * factor)
        unconverted.append(_unknown(items, names, factor))
    left = tuple(
        replace(room, quantity=None if room.quantity is None or np.isnan(gone) else room.quantity - gone)
        for room, gone in zip(rooms, taken.tolist(), strict=True)
    )
    return left, distinct(unconverted)


def less_accepted(network: Network, accepted: pa.Table) -> tuple[list[Room], pa.Table]:
    """The same of the network's rooms, of which only those that `accepted` changes, and had something left."""
    left, unconverted = less(network.rooms, accepted, network.units)
    changed = {number for limit in _limits_of(network.rooms, accepted) for number in np.unique(limit).tolist()} - {-1}
    return [left[number] for number in sorted(changed) if network.rooms[number].quantity is not None], unconverted


def limited(network: Network, transfers: pa.Table) -> npt.NDArray[np.bool_]:
    """Which of these a limit touches."""
    centre, route = _limits_of(network.rooms, transfers)
    return (centre >= 0) | (route >= 0)


def under_limits(network: Network, transfers: pa.Table) -> Limited:
    """The transfers that limits touch, of all blocks, each with what it gets. The most urgent first, then by item and
    location. One whose item cannot be counted in the unit of its limit gets nothing, and neither does one under a
    limit that what was accepted made unknown."""
    transfers = transfers.sort_by([(name, "ascending") for name in ("urgency", *KEYS)]).combine_chunks()
    limits = _limits_of(network.rooms, transfers)
    items = transfers.column("item_code")
    names = [_units_of(network.rooms, limit) for limit in limits]
    takes = [network.units.factors(items, name) for name in names]
    unconverted = distinct([_unknown(items, name, factor) for name, factor in zip(names, takes, strict=True)])
    unknown = np.isnan(takes[0]) | np.isnan(takes[1])
    gone = np.array([room.quantity is None for room in network.rooms] + [False])  # the last one: without a limit
    closed = ~unknown & (gone[limits[0]] | gone[limits[1]])
    counted = ~unknown & ~closed
    transfers = transfers.filter(pa.array(counted))
    centre, route = (limit[counted] for limit in limits)
    left = {number: room.quantity for number, room in enumerate(network.rooms) if room.quantity is not None}

    lot = number(transfers, "lot_multiple", 1.0)
    first = np.maximum(lot, rounded_up(np.zeros(len(lot)), number(transfers, "minimum_order_quantity"), lot))
    each = takes[0][counted], takes[1][counted]
    gets, cut = within_limits(number(transfers, "quantity"), lot, first, centre, route, left, each)
    why = transfers.column("limited_by").combine_chunks()
    for number_, limit in ((BY_CENTRE, LimitedBy.SOURCE_CAPACITY), (BY_ROUTE, LimitedBy.ROUTE_CAPACITY)):
        why = pc.if_else(pa.array(cut == number_), pa.scalar(limit.value, pa.string()), why)
    for name, values in (
        ("quantity", pa.array(gets)),
        ("suggested_quantity", pa.array(gets)),
        ("limited_by", why),
    ):
        transfers = transfers.set_column(transfers.column_names.index(name), name, values)
    some = gets > 0
    skipped = {OVER_CAPACITY: (~some).sum(), NO_CONVERSION: unknown.sum(), NOT_COUNTABLE: closed.sum()}
    return Limited(
        transfers.filter(pa.array(some)),
        +Counter({reason: int(count) for reason, count in skipped.items()}),
        unconverted,
    )


def distinct(unconverted: Sequence[pa.Table]) -> pa.Table:
    """Each item and unit once."""
    return pa.concat_tables([UNCONVERTED.empty_table(), *unconverted]).group_by(UNCONVERTED.names).aggregate([])


def _unknown(items: Any, units: Any, factor: npt.NDArray[np.float64]) -> pa.Table:  # noqa: ANN401 - Arrow arrays
    return pa.table([items, units], schema=UNCONVERTED).filter(pa.array(np.isnan(factor)))


def _units_of(rooms: Sequence[Room], limit: Ints) -> pa.Array[Any]:
    """The unit of each of these limits; null for -1, and for one in the items' own units."""
    names: pa.Array[Any] = pa.array([*(room.unit for room in rooms), None], pa.string())
    return names.take(np.where(limit < 0, len(rooms), limit))


def _limits_of(limits: Sequence[Room], transfers: pa.Table) -> tuple[Ints, Ints]:
    """The number of the centre's limit and of the route's for each transfer, -1 without one."""
    sources = transfers.column("source_location_code")

    def those(numbers: list[int], codes: list[str], of: Any) -> Ints:  # noqa: ANN401 - Arrow arrays
        found = place_of(of, pa.array(codes, pa.string()))
        return np.where(found >= 0, np.append(np.array(numbers, dtype=np.int64), -1)[found], -1)

    centres = [(number, one.source) for number, one in enumerate(limits) if one.location is None]
    routes = [(number, one) for number, one in enumerate(limits) if one.location is not None]
    centre = those([number for number, _ in centres], [source for _, source in centres], sources)
    # A location has one route in the network. An item that comes from elsewhere does not use it.
    route = those(
        [number for number, _ in routes], [one.location or "" for _, one in routes], transfers.column("location_code")
    )
    if routes:
        its_source: Any = pa.array([one.source for one in limits], pa.string())
        same: Any = pc.equal(its_source.take(pa.array(np.maximum(route, 0))), sources.combine_chunks())
        route = np.where(same.to_numpy(zero_copy_only=False), route, -1)
    return centre, route
