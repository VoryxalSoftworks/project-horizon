"""What a comment may say, and which cells are the same, without a database (issue #108)."""

from __future__ import annotations

import pytest

from horizon.modules.planning.domain.comments import MAX_LENGTH, check_text, key_of, plain
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import Lines
from horizon.modules.planning.domain.errors import InvalidComment
from horizon.modules.planning.domain.grid import OUTSIDE, Filter, Hierarchy, Level

# Items A and C are under brands B and D, in line L. N is under no node.
PRODUCT = Lines({"A": {2: "B", 3: "L"}, "C": {2: "D", 3: "L"}}, {"B": {2: "B", 3: "L"}, "D": {2: "D", 3: "L"}})
LINES = {hierarchy: Lines({}, {}) for hierarchy in Hierarchy} | {Hierarchy.PRODUCT: PRODUCT}


def at(level: int, *codes: str, hierarchy: Hierarchy = Hierarchy.PRODUCT) -> Filter:
    return Filter(Level(hierarchy, level), codes)


STORE = at(1, "S", hierarchy=Hierarchy.LOCATION)


@pytest.mark.parametrize(
    ("scope", "said"),
    [
        ((at(3, "L"), at(2, "B"), at(1, "A")), (at(1, "A"),)),
        ((at(1, "C", "A"), at(2, "D", "B")), (at(1, "A", "C"),)),
        ((at(1, "A", "C"), at(2, "B")), (at(1, "A", "C"), at(2, "B"))),  # the brand leaves an item out
        ((at(1, "N"), at(3, OUTSIDE)), (at(1, "N"),)),
        ((at(3, OUTSIDE),), (at(2, OUTSIDE),)),  # no item is under a line and no brand
        ((at(3, OUTSIDE), at(2, OUTSIDE)), (at(2, OUTSIDE),)),
        ((at(1, "A", "C"), at(1, "A")), (at(1, "A"),)),
        ((at(1, "A"), STORE), (STORE, at(1, "A"))),
        ((), ()),
    ],
)
def test_the_same_series_are_said_in_one_way(scope: tuple[Filter, ...], said: tuple[Filter, ...]) -> None:
    assert plain(scope, LINES) == said
    assert key_of(plain(scope[::-1], LINES), None) == key_of(said, None)


def test_other_series_are_another_cell() -> None:
    keys = {
        key_of(scope, kind) for scope in ((), (at(1, "A"),), (at(2, "A"),), (STORE,)) for kind in (None, *DemandType)
    }
    assert len(keys) == 4 * (1 + len(DemandType))
    with pytest.raises(InvalidComment):
        plain((at(1, "A"), at(1, "C")), LINES)


@pytest.mark.parametrize(
    ("text", "mentions"),
    [
        ("", []),
        ("  ", []),
        ("x" * (MAX_LENGTH + 1), []),
        ("no place", ["a"]),
        ("@[1] and nobody at @[2]", ["a"]),
        ("@[1] @[2]", ["a", "a"]),
        ("@[0]", []),
        (" ".join(f"@[{n}]" for n in range(1, 12)), [str(n) for n in range(11)]),
    ],
)
def test_a_text_and_its_mentions_fit(text: str, mentions: list[str]) -> None:
    with pytest.raises(InvalidComment):
        check_text(text, mentions)


def test_a_text_is_kept_as_it_was_written() -> None:
    assert check_text("  @[2]: ask @[1] <b>\n@[2] ", ["a", "b"]) == "@[2]: ask @[1] <b>\n@[2]"
    assert check_text("a@b.test [1] @1", []) == "a@b.test [1] @1"
