import pytest

from horizon.modules.catalog import api
from horizon.modules.catalog.domain.hierarchy import check_hierarchy

LEVELS = [{"level": 1}, {"level": 2}, {"level": 3}]
NODES = [
    {"level": 3, "node_code": "CAT", "parent_code": None},
    {"level": 2, "node_code": "BRAND", "parent_code": "CAT"},
]
LEAVES = {"BRAND": 1}
FOUR = [*LEVELS, {"level": 4}]


def node(level: int, code: str, parent: str | None) -> dict[str, object]:
    return {"level": level, "node_code": code, "parent_code": parent}


def test_a_well_formed_hierarchy_passes() -> None:
    check_hierarchy("product", LEVELS, NODES, LEAVES)


@pytest.mark.parametrize(
    ("levels", "nodes", "leaves", "message"),
    [
        ([{"level": 1}, {"level": 3}], NODES, LEAVES, "without gaps"),
        ([{"level": 1}], [], {}, "at least one above"),
        (LEVELS, [{"level": 2, "node_code": "BRAND", "parent_code": None}], LEAVES, "one level below"),
        (LEVELS, [*NODES, {"level": 2, "node_code": "B2", "parent_code": "BRAND"}], LEAVES, "one level below"),
        (LEVELS, [{"level": 2, "node_code": "BRAND", "parent_code": "BRAND"}], LEAVES, "one level below"),
        (LEVELS, [node(3, "CAT", "BRAND"), node(2, "BRAND", "CAT")], LEAVES, "one level below"),  # a cycle
        (FOUR, [node(4, "TOP", None), node(2, "BRAND", "TOP")], LEAVES, "one level below"),  # skips a level
        (LEVELS, [node(2, "BRAND", "NOPE")], LEAVES, "one level below"),
        (LEVELS, NODES, {"CAT": 1}, "level-2 node"),
        (LEVELS, NODES, {"NOPE": 1}, "level-2 node"),
    ],
)
def test_a_broken_tree_is_refused_without_naming_codes(
    levels: list[dict[str, object]], nodes: list[dict[str, object]], leaves: dict[str, int], message: str
) -> None:
    with pytest.raises(api.InvalidHierarchy, match=message) as error:
        check_hierarchy("product", levels, nodes, leaves)
    assert "SKU1" not in str(error.value) and "BRAND" not in str(error.value)
