from pathlib import Path

import pyarrow.parquet as pq

LEAVES = {"product": "items", "location": "locations", "customer": "customers", "channel": "channels"}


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
    leaves = pq.read_table(tiny / "canonical/hierarchy_leaves.parquet").to_pylist()
    for hierarchy, table in LEAVES.items():
        members = {leaf["member_code"]: leaf["node_code"] for leaf in leaves if leaf["hierarchy"] == hierarchy}
        codes = pq.read_table(tiny / f"canonical/{table}.parquet").column(0).to_pylist()
        assert set(members) == set(codes), hierarchy  # every entity is a leaf, once
        for member, code in members.items():
            seen: list[int] = []
            while code is not None:
                node = by_code[(hierarchy, code)]
                seen.append(node["level"])
                code = node["parent_code"]
            assert seen == list(range(2, depth[hierarchy] + 1)), (hierarchy, member)
