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

GOLDEN = {
    "canonical/channels.csv": "02a69a747e7eee774e43060f73d11be4f1ce006a30ae5b0fbe779d811867d6e9",
    "canonical/customers.csv": "6eef193efaf78d1fe61e552c7ffdbfdbfd8f07605e06876e05cb0c61da5d52a6",
    "canonical/demand_history.csv": "070c41eb79f345f7d11f7b154a7a44946f4e999d2b6c5ff6c5230a8aec2616e9",
    "canonical/hierarchy_levels.csv": "e986743e916363dcb40bead75d1e0ac8d20c249108b7cc390b9c18da112faf9b",
    "canonical/hierarchy_nodes.csv": "80fc220ed4fd27f8f1e83ae7211ab8d893e7d0834a0c3ebc991d2a01ba8b7a01",
    "canonical/inventory_snapshot.csv": "ddfb545dcfcb0156c94c97c182f32a34b42c1d5597a07925183378a5c3981818",
    "canonical/items.csv": "b14a583792a287e90fbc6b3ed17d18cb6ff1ee3ce16bb475072359232aeb4e3e",
    "canonical/locations.csv": "d342ba6f941af12eafe7bb0b8d1fefd2018b9a258d95855f3fbff0e3ff6302d3",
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


def test_tiny_dataset_matches_the_pinned_hashes(tiny: Path) -> None:
    changed = sorted(name for name, digest in GOLDEN.items() if _content_hash(tiny / name) != digest)
    assert not changed, f"synthetic output changed: {changed}"
