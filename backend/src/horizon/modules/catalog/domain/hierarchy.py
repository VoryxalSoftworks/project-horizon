"""The shape of one hierarchy version: levels 1..n without gaps, every node one level below its parent and
the top level without one, and every leaf under a level-2 node (01-domain-model §5). Messages name rules
and counts, never codes, which are the tenant's data."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from horizon.modules.catalog.domain.errors import InvalidHierarchy

Row = Mapping[str, object]


def check_hierarchy(
    hierarchy: str, levels: Sequence[Row], nodes: Sequence[Row], leaves_per_node: Mapping[str, int]
) -> None:
    """`leaves_per_node` counts the leaves under each node code they name: one entry per node, not per leaf."""
    numbers = sorted(int(str(row["level"])) for row in levels)
    if numbers != list(range(1, len(numbers) + 1)) or len(numbers) < 2:
        raise InvalidHierarchy(f"{hierarchy}: levels must run from 1 without gaps, with at least one above the leaves")
    top = numbers[-1]
    level_of = {str(row["node_code"]): int(str(row["level"])) for row in nodes}
    broken = 0
    for row in nodes:
        level, parent = int(str(row["level"])), row["parent_code"]
        if level > top:
            broken += 1
        elif parent is None:
            broken += level != top
        else:
            broken += level_of.get(str(parent)) != level + 1
    if broken:
        raise InvalidHierarchy(f"{hierarchy}: {broken} nodes are not one level below their parent")
    stray = sum(count for code, count in leaves_per_node.items() if level_of.get(code) != 2)
    if stray:
        raise InvalidHierarchy(f"{hierarchy}: {stray} leaves are not under a level-2 node")
