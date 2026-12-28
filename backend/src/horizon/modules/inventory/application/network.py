"""The supply network of a calculation (06-inventory-optimization §6, issue #127): the worker's side.

It reads the network once, adds to each block of items the centres that the run does not have, finds the source of each
item-location, and applies the limits, which cross items, after the last block. The numbers are `distribution`'s.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
from sqlalchemy import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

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
from horizon.modules.inventory.domain.policies import REVIEW_DAYS, PolicyValues
from horizon.modules.inventory.domain.recommendations import LimitedBy
from horizon.modules.inventory.domain.supply_network import MAX_LIMIT_DAYS, Limit, SupplyNetwork
from horizon.modules.inventory.infrastructure import policies_table, supply_network_table
from horizon.modules.inventory.infrastructure import recommendations_table as table

NO_LEAD_TIME = "no_lead_time"  # as the run says it
_TIMES = ["lead_time_days", "review_days"]


@dataclass(frozen=True, slots=True)
class Room:
    """What a limit leaves for this calculation."""

    source: str
    location: str | None  # None: of all that the source sends
    quantity: float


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
    promised: pa.Table  # item_code, location_code, promised
    rooms: tuple[Room, ...]


async def read_network(
    connection: AsyncConnection, known: pa.Table, *, balance_day: date, today: date, since: datetime
) -> tuple[int | None, Network | None]:
    """The version of the tenant's network, and what a calculation needs of it; None without locations. `known` is
    the item-locations of master data. `since`: what is accepted later is looked at when the calculation ends."""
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
    sent = await table.sent(connection, today - timedelta(days=MAX_LIMIT_DAYS - 1), since)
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
        promised=await table.promised(connection, balance_day),
        rooms=rooms(saved, sent, today),
    )


def rooms(network: SupplyNetwork, sent: Sequence[RowMapping], today: date) -> tuple[Room, ...]:
    """What was accepted in the days of each limit is taken off it."""
    by_source: dict[str, list[tuple[date, float]]] = defaultdict(list)
    by_route: dict[tuple[str, str], list[tuple[date, float]]] = defaultdict(list)
    for row in sent:
        by_source[row["source_location_code"]].append((row["day"], row["quantity"]))
        by_route[row["source_location_code"], row["location_code"]].append((row["day"], row["quantity"]))

    def left(limit: Limit, given: list[tuple[date, float]]) -> float:
        first = today - timedelta(days=limit.days - 1)
        return limit.quantity - sum(quantity for day, quantity in given if day >= first)

    found = []
    for one in network.locations:
        code, source = one.location_code, one.source_location_code
        if one.shipping_limit is not None:
            found.append(Room(code, None, left(one.shipping_limit, by_source.get(code, []))))
        if one.supply_limit is not None and source is not None:
            found.append(Room(source, code, left(one.supply_limit, by_route.get((source, code), []))))
    return tuple(found)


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


def limited(network: Network, transfers: pa.Table) -> npt.NDArray[np.bool_]:
    """Which of these a limit touches."""
    centre, route, _ = _limits_of(network.rooms, transfers)
    return (centre >= 0) | (route >= 0)


def under_limits(network: Network, transfers: pa.Table) -> tuple[pa.Table, int]:
    """The transfers that limits touch, of all blocks, each with what it gets, and how many get nothing. The most
    urgent first, then by item and location."""
    transfers = transfers.sort_by([(name, "ascending") for name in ("urgency", *KEYS)]).combine_chunks()
    centre, route, left = _limits_of(network.rooms, transfers)
    lot = number(transfers, "lot_multiple", 1.0)
    first = np.maximum(lot, rounded_up(np.zeros(len(lot)), number(transfers, "minimum_order_quantity"), lot))
    gets, cut = within_limits(number(transfers, "quantity"), lot, first, centre, route, left)
    why = np.array(transfers.column("limited_by").to_pylist(), dtype=object)
    why[cut == BY_CENTRE] = LimitedBy.SOURCE_CAPACITY.value
    why[cut == BY_ROUTE] = LimitedBy.ROUTE_CAPACITY.value
    for name, values in (
        ("quantity", pa.array(gets)),
        ("suggested_quantity", pa.array(gets)),
        ("limited_by", pa.array(why.tolist(), pa.string())),
    ):
        transfers = transfers.set_column(transfers.column_names.index(name), name, values)
    some = gets > 0
    return transfers.filter(pa.array(some)), int((~some).sum())


def _limits_of(limits: Sequence[Room], transfers: pa.Table) -> tuple[Ints, Ints, dict[int, float]]:
    """The number of the centre's limit and of the route's for each transfer, -1 without one, and what each leaves."""
    left = {number: one.quantity for number, one in enumerate(limits)}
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
        codes = [one.source for one in limits]
        same = [
            number >= 0 and codes[number] == source
            for number, source in zip(route.tolist(), sources.to_pylist(), strict=True)
        ]
        route = np.where(np.array(same, dtype=bool), route, -1)
    return centre, route, left
