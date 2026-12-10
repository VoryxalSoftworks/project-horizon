from pathlib import Path

import pyarrow.csv as pacsv
import pyarrow.parquet as pq

LEAVES = {
    "product": ("items", "item_code", "product_line_code"),
    "location": ("locations", "location_code", "city_code"),
    "customer": ("customers", "customer_code", "customer_group_code"),
    "channel": ("channels", "channel_code", "channel_type_code"),
}


def test_four_hierarchies_up_to_eight_levels(tiny: Path) -> None:
    levels = pq.read_table(tiny / "canonical/hierarchy_levels.parquet").to_pylist()
    depth: dict[str, int] = {}
    for row in levels:
        depth[row["hierarchy"]] = max(depth.get(row["hierarchy"], 0), row["level"])
    assert set(depth) == set(LEAVES)
    assert all(1 <= levels_ <= 8 for levels_ in depth.values())
    assert depth["product"] == 8


def test_every_leaf_has_one_ancestor_per_level(tiny: Path) -> None:
    nodes = pq.read_table(tiny / "canonical/hierarchy_nodes.parquet").to_pylist()
    depth = {}
    for row in pq.read_table(tiny / "canonical/hierarchy_levels.parquet").to_pylist():
        depth[row["hierarchy"]] = max(depth.get(row["hierarchy"], 0), row["level"])
    by_code = {(n["hierarchy"], n["node_code"]): n for n in nodes}
    for hierarchy, (table, _, parent_column) in LEAVES.items():
        for leaf in pacsv.read_csv(tiny / f"canonical/{table}.csv").to_pylist():
            code, seen = leaf[parent_column], []
            while code is not None:
                node = by_code[(hierarchy, code)]
                seen.append(node["level"])
                code = node["parent_code"]
            assert seen == list(range(2, depth[hierarchy] + 1)), (hierarchy, leaf)
