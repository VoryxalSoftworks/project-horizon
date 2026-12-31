"""Which location supplies which and what its limits count (issues #127 and #576,
06-inventory-optimization §6)."""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np
import pyarrow as pa
import pytest

from horizon.modules.inventory.application.network import Network, Room, less, less_accepted, under_limits
from horizon.modules.inventory.application.units import NO_FACTORS, Units
from horizon.modules.inventory.domain.errors import InvalidSupplyNetwork
from horizon.modules.inventory.domain.supply_network import MAX_LEVELS, Limit, SuppliedLocation, check_network

UNITS = Units(
    pa.Table.from_pylist(
        [
            {"item_code": "A", "unit": "KG", "factor": 2.0},
            {"item_code": "B", "unit": "KG", "factor": 1.0},  # its own unit
            {"item_code": "C", "unit": "PAL", "factor": 0.25},  # and nothing in KG
        ],
        schema=NO_FACTORS.schema,
    )
)


def network(**source: str | None) -> list[SuppliedLocation]:
    return [SuppliedLocation(code, above) for code, above in source.items()]


def test_a_network_of_three_levels() -> None:
    check_network(network(S1="NORTH", S2="NORTH", S3="NATIONAL", NORTH="NATIONAL", NATIONAL=None, ALONE=None))
    check_network([])


@pytest.mark.parametrize(
    ("given", "named"),
    [(network(A="A"), "A"), (network(A="B", B="A", C="A"), "A, B"), (network(C="A", A="B", B="D", D="A"), "A, B, D")],
)
def test_a_cycle_is_refused(given: list[SuppliedLocation], named: str) -> None:
    with pytest.raises(InvalidSupplyNetwork, match=f"supply each other: {named}$"):
        check_network(given)


def test_more_than_five_levels_are_refused() -> None:
    line = {f"L{depth}": f"L{depth - 1}" if depth else None for depth in range(MAX_LEVELS + 1)}
    for order in (list(line), list(reversed(line))):
        with pytest.raises(InvalidSupplyNetwork, match="at most 5 levels, and these are below: L5"):
            check_network(network(**{code: line[code] for code in order}))
        check_network(network(**{code: line[code] for code in order if code != "L5"}))


def test_a_location_has_one_source() -> None:
    with pytest.raises(InvalidSupplyNetwork, match="given once: S"):
        check_network([*network(A=None, B=None, S="A"), SuppliedLocation("S", "B")])
    with pytest.raises(InvalidSupplyNetwork, match="of the network too: B"):
        check_network(network(A="B"))
    with pytest.raises(InvalidSupplyNetwork, match="with a source: A"):
        check_network([SuppliedLocation("A", supply_limit=Limit(10, 7))])


def test_a_refusal_names_ten_codes_at_most() -> None:
    with pytest.raises(InvalidSupplyNetwork, match="X09 and 5 more"):
        check_network(network(**{f"S{number:02}": f"X{number:02}" for number in range(15)}))


def limits(*rooms: Room) -> Network:
    """A network of which only the limits count."""
    nothing: Any = None
    return Network(1, nothing, nothing, nothing, nothing, nothing, nothing, nothing, rooms, UNITS, nothing)


def asked(*rows: tuple[str, str, float]) -> pa.Table:
    """Transfers from HUB, the most urgent first: item, location and quantity."""
    return pa.table(
        {
            "urgency": list(range(len(rows))),
            "item_code": [item for item, _, _ in rows],
            "location_code": [place for _, place, _ in rows],
            "source_location_code": ["HUB"] * len(rows),
            "quantity": [quantity for _, _, quantity in rows],
            "suggested_quantity": [quantity for _, _, quantity in rows],
            "limited_by": pa.nulls(len(rows), pa.string()),
            "lot_multiple": pa.nulls(len(rows), pa.float64()),
            "minimum_order_quantity": pa.nulls(len(rows), pa.float64()),
        }
    )


def accepted(*rows: tuple[str, str, float], day: date = date(2027, 1, 10)) -> pa.Table:
    return asked(*rows).append_column("day", pa.array([day] * len(rows), pa.date32()))


def test_a_limit_in_a_unit_counts_each_item_by_its_conversion() -> None:
    found = under_limits(limits(Room("HUB", None, 100, "KG")), asked(("A", "S1", 30), ("B", "S1", 35), ("A", "S2", 9)))
    assert found.transfers.column("quantity").to_pylist() == [30, 35, 2]  # 60, 35 and 4 kg
    assert (found.skipped, found.unconverted.num_rows) == ({}, 0)
    whole = under_limits(limits(Room("HUB", None, 100)), asked(("A", "S1", 30), ("C", "S1", 35), ("A", "S2", 50)))
    assert whole.transfers.column("quantity").to_pylist() == [30, 35, 35]  # without a unit: as they are


def test_an_item_without_a_conversion_gets_nothing_under_the_limit() -> None:
    rooms = Room("HUB", None, 100, "KG"), Room("HUB", "S2", 5, "PAL")
    found = under_limits(limits(*rooms), asked(("C", "S1", 1), ("B", "S1", 10), ("A", "S2", 1)))
    assert found.transfers.column("item_code").to_pylist() == ["B"]
    assert found.skipped == {"no_unit_conversion": 2}
    named = sorted((row["item_code"], row["unit"]) for row in found.unconverted.to_pylist())
    assert named == [("A", "PAL"), ("C", "KG")]


def test_what_was_accepted_is_taken_off_in_the_unit_of_the_limit() -> None:
    rooms = Room("HUB", None, 100, "KG"), Room("HUB", "S1", 50), Room("HUB", "S2", 5, "PAL")
    sent = accepted(("A", "S1", 30), ("B", "S2", 5))
    left, unconverted = less(rooms, sent, UNITS)
    assert [room.quantity for room in left] == [35, 20, None]  # B has no pallets: what is left of them is unknown
    assert unconverted.to_pylist() == [{"item_code": "B", "unit": "PAL"}]
    days = np.array(["2027-01-11", "2027-01-10", "2027-01-11"], dtype="datetime64[D]")
    left, unconverted = less(rooms, sent, UNITS, first=days)  # it is in the days of the second only
    assert ([room.quantity for room in left], unconverted.num_rows) == ([100, 20, 5], 0)

    closed = under_limits(limits(*left[:2], Room("HUB", "S2", None, "PAL")), asked(("C", "S2", 1), ("B", "S1", 4)))
    assert closed.skipped == {"no_unit_conversion": 1}  # C has no KG, which is told first
    closed = under_limits(limits(Room("HUB", "S2", None, "PAL")), asked(("C", "S2", 1)))
    assert (closed.transfers.num_rows, closed.skipped) == (0, {"limit_not_countable": 1})


def test_only_the_limits_that_an_acceptance_touches_are_looked_at_again() -> None:
    rooms = Room("HUB", "S1", 100, "KG"), Room("HUB", "S2", 40, "KG"), Room("HUB", "S3", None, "KG")
    left, unconverted = less_accepted(limits(*rooms), accepted(("A", "S1", 30), ("A", "S3", 1)))
    assert ([(room.location, room.quantity) for room in left], unconverted.num_rows) == ([("S1", 40)], 0)
