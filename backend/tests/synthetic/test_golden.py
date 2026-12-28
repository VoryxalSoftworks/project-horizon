"""The tiny dataset is pinned byte for byte.

The order of random draws is part of the output contract (demand.py). If this test fails after a change
that is meant to change the data, regenerate the hashes and say why in the pull request; anything that
reads the synthetic data (benchmarks, expected values in other tests) may need the same update.
Parquet files are compared by content, since their metadata names the pyarrow version.
"""

import hashlib
import io
from pathlib import Path

import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import pytest

GOLDEN = {
    "canonical/channels.csv": "e20d06101e923c01ab7d075edecb602990b6109da4b746f1bacc5cc4c440a66c",
    "canonical/customers.csv": "7e92d96bfd7642dbcd1ffbcfe14e0d9740a387d961f72c551e8b4fe26f008795",
    "canonical/demand_history.csv": "070c41eb79f345f7d11f7b154a7a44946f4e999d2b6c5ff6c5230a8aec2616e9",
    "canonical/hierarchy_leaves.csv": "156e5ab6d3349913d797e04977ecd63a2ac362e30180113e82acccffc80288a5",
    "canonical/hierarchy_levels.csv": "e986743e916363dcb40bead75d1e0ac8d20c249108b7cc390b9c18da112faf9b",
    "canonical/hierarchy_nodes.csv": "2c6908863aea73a33635c06d90b5990cd0fd036dc47e8c8e861cb1ecb9dfbe43",
    "canonical/inventory_snapshot.csv": "ddfb545dcfcb0156c94c97c182f32a34b42c1d5597a07925183378a5c3981818",
    "canonical/items.csv": "5a78b595f27496185d17d35f56736dc5daf71d823e2e43b0c203fce2fbb64184",
    "canonical/locations.csv": "1f27e449d236c110eb3262ec0de13cafe66ccfe24fad32b5f4b44eec56d3b6ec",
    "erp/SA1.csv": "e3dc4e620945b1ce4e29f733290f5b0f1f81213d607af957a7c4b05316fb1b4b",
    "erp/SB1.csv": "674a6726f0a211b700b4b6508324a01dc69b22d381628e94a9a07b8b78afed8d",
    "erp/SB2.csv": "bf0cbeb6000a6eb882b0cce062b09025e8890185247278f1bff0293b972c2e4f",
    "erp/SD2.csv": "8006bdde8ff6033fa9e3c04d3ea139247aec1cce38251c9bc201dde234e3e4a5",
    "erp/SM0.csv": "4b43fc316e7b3fa241b44500ee59d72e8d04e07959896e9e714461de5c747bc2",
    "truth/truth.parquet": "8e6ff77680870b77d2530f02db7c35da400b109db2a9d38053ac17259a576d4a",
}


def _content_hash(path: Path) -> str:
    if path.suffix == ".parquet":
        buffer = io.BytesIO()
        pacsv.write_csv(pq.read_table(path), buffer)
        return hashlib.sha256(buffer.getvalue()).hexdigest()
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.whole
def test_tiny_dataset_matches_the_pinned_hashes(tiny: Path) -> None:
    changed = sorted(name for name, digest in GOLDEN.items() if _content_hash(tiny / name) != digest)
    assert not changed, f"synthetic output changed: {changed}"
