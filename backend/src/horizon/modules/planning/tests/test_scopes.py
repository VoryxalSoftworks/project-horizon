"""Whether an edit is inside a data scope (issue #562), judged by the nodes that it names."""

from __future__ import annotations

import uuid

import pytest

from horizon.core.data_scope import DataScope, Dimension, Limit
from horizon.modules.planning.domain.edits import Lines
from horizon.modules.planning.domain.grid import OUTSIDE, Filter, Hierarchy, Level
from horizon.modules.planning.domain.scopes import covers

# L1 and L2 are stores of the state SP, in the region South; L3 is of RJ, in the North; L4 is under no node.
LINES = {hierarchy: Lines({}, {}) for hierarchy in Hierarchy} | {
    Hierarchy.LOCATION: Lines(
        {"L1": {2: "SP", 3: "South"}, "L2": {2: "SP", 3: "South"}, "L3": {2: "RJ", 3: "North"}},
        {"SP": {2: "SP", 3: "South"}, "RJ": {2: "RJ", 3: "North"}, "South": {3: "South"}, "North": {3: "North"}},
    )
}


def at(level: int, *codes: str, hierarchy: Hierarchy = Hierarchy.LOCATION) -> Filter:
    return Filter(Level(hierarchy, level), codes)


def scope(*limits: tuple[Dimension, int, str]) -> DataScope:
    return DataScope(uuid.uuid4(), tuple(Limit(name, level, (code,)) for name, level, code in limits))


SOUTH = scope((Dimension.LOCATION, 3, "South"))
SOUTH_RETAIL = scope((Dimension.LOCATION, 3, "South"), (Dimension.CHANNEL, 1, "Retail"))
RETAIL = at(1, "Retail", hierarchy=Hierarchy.CHANNEL)


@pytest.mark.parametrize(
    "filters",
    [(at(3, "South"),), (at(2, "SP"),), (at(1, "L1", "L2"),), (at(2, "SP", "RJ"), at(1, "L1"))],
)
def test_an_edit_of_nodes_under_the_scopes_is_inside(filters: tuple[Filter, ...]) -> None:
    assert covers(SOUTH, filters, LINES)


@pytest.mark.parametrize(
    "filters",
    [
        (),  # the whole plan
        (RETAIL,),  # any region
        (at(3, "South", "North"),),
        (at(2, "SP", "RJ"),),
        (at(1, "L1", "L3"),),
        (at(1, "L1", "L4"),),  # one under no node
        (at(1, "unknown"),),
        (at(3, OUTSIDE),),
        (at(4, "Brazil"),),  # above the scope's
    ],
)
def test_an_edit_partly_outside_is_refused(filters: tuple[Filter, ...]) -> None:
    assert not covers(SOUTH, filters, LINES)


def test_every_hierarchy_of_the_scope_has_to_hold() -> None:
    assert covers(SOUTH_RETAIL, (at(2, "SP"), RETAIL), LINES)
    assert not covers(SOUTH_RETAIL, (at(2, "SP"),), LINES)
    assert not covers(SOUTH_RETAIL, (RETAIL,), LINES)


def test_a_scope_of_single_members_covers_no_node() -> None:
    only = scope((Dimension.LOCATION, 1, "L1"))
    assert covers(only, (at(1, "L1"),), LINES)
    assert not covers(only, (at(1, "L2"),), LINES)
    assert not covers(only, (at(2, "SP"),), LINES)
