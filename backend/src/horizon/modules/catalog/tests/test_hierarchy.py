import pytest

from horizon.modules.catalog import api
from horizon.modules.catalog.domain.hierarchy import check_hierarchy

LEVELS = [{"level": 1}, {"level": 2}, {"level": 3}]
NODES = [
    {"level": 3, "node_code": "CAT", "parent_code": None},
    {"level": 2, "node_code": "BRAND", "parent_code": "CAT"},
]
LEAVES = [{"member_code": "SKU1", "node_code": "BRAND"}]


def test_a_well_formed_hierarchy_passes() -> None:
    check_hierarchy("product", LEVELS, NODES, LEAVES)


@pytest.mark.parametrize(
    ("levels", "nodes", "leaves", "message"),
    [
        ([{"level": 1}, {"level": 3}], NODES, LEAVES, "without gaps"),
        ([{"level": 1}], [], [], "at least one above"),
        (LEVELS, [{"level": 2, "node_code": "BRAND", "parent_code": None}], LEAVES, "one level below"),
        (LEVELS, [*NODES, {"level": 2, "node_code": "B2", "parent_code": "BRAND"}], LEAVES, "one level below"),
        (LEVELS, NODES, [{"member_code": "SKU1", "node_code": "CAT"}], "level-2 node"),
        (LEVELS, NODES, [{"member_code": "SKU1", "node_code": "NOPE"}], "level-2 node"),
    ],
)
def test_a_broken_tree_is_refused_without_naming_codes(
    levels: list[dict[str, object]], nodes: list[dict[str, object]], leaves: list[dict[str, object]], message: str
) -> None:
    with pytest.raises(api.InvalidHierarchy, match=message) as error:
        check_hierarchy("product", levels, nodes, leaves)
    assert "SKU1" not in str(error.value) and "BRAND" not in str(error.value)
