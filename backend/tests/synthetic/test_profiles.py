import time
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from horizon.synthetic import MAX_SERIES, PROFILES, resolve, write_dataset
from horizon.synthetic.hierarchies import build_master_data


def _distinct_series(series: int) -> int:
    master = build_master_data(series, n_periods=156, seed=42)
    keys = np.stack([master.series_item, master.series_location, master.series_customer, master.series_channel])
    return int(np.unique(keys, axis=1).shape[1])


def test_default_profile_has_about_20k_series() -> None:
    assert resolve().series == 20_000
    assert _distinct_series(20_000) == 20_000


def test_large_profile_has_200k_series() -> None:
    assert PROFILES["large"].series == MAX_SERIES == 200_000
    assert _distinct_series(200_000) == 200_000


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"series": 200_001}, "series must be between"),
        ({"series": 0}, "series must be between"),
        ({"years": 11}, "years must be between"),
        ({"bucket": "day"}, "bucket must be"),
        ({"seed": -1}, "seed must be"),
        ({"seed": 2**64}, "seed must be between 0 and 2\\*\\*64 - 1"),
        ({"chunk_size": 100}, "chunk size must be"),
        ({"until": date(2026, 12, 29)}, "until must be a Monday"),
    ],
)
def test_rejects_sizes_above_the_limits(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        resolve("tiny", **overrides)  # type: ignore[arg-type]


def test_tiny_profile_generates_within_budget(tmp_path: Path) -> None:
    started = time.perf_counter()
    manifest = write_dataset(resolve("tiny"), tmp_path)
    assert time.perf_counter() - started < 30  # the CI budget for the whole tiny workflow is 2 minutes
    assert manifest["series"] <= 200
    assert manifest["periods"] <= 2 * 52
