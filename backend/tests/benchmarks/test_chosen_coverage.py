"""The interval of what a run would publish, on the CI sample (issue #28).

Only the whole is judged here. A class of the sample has too few series to judge: with seed 42 its lumpy class, 36
series, is covered 88.5 % of the time, and with four other seeds 82.4 to 82.8 %. Classes and lags are judged on
`m5-ca1-weekly` (docs/03-engineering/testing-strategy.md §5)."""

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from horizon.benchmarks.chosen import Level, _level, levels_of
from horizon.benchmarks.compare import COVERAGE_BAND
from horizon.benchmarks.manifest import load_manifest
from horizon.benchmarks.results import Coverage, Result
from horizon.benchmarks.runner import run

# Each test generates or scores a dataset.
pytestmark = pytest.mark.slow
MANIFEST = Path(__file__).resolve().parents[3] / "benchmarks" / "datasets.toml"


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory) -> Result:
    _, path = run(load_manifest(MANIFEST), "synthetic-tiny", tmp_path_factory.mktemp("benchmarks"), chosen=True)
    return Result.read(path)


def test_the_chosen_forecast_covers_75_to_85_percent(stored: Result) -> None:
    whole = stored.chosen_coverage[0]
    assert (whole.scope, whole.periods) == ("all", 200 * 13)
    assert whole.share is not None and COVERAGE_BAND[0] <= whole.share <= COVERAGE_BAND[1]
    assert stored.models["chosen"].metrics["coverage_80"] == pytest.approx(whole.share)


def test_the_coverage_of_every_class_and_lag_is_reported(stored: Result) -> None:
    found = {scope.scope: scope for scope in stored.chosen_coverage}
    classes = ("smooth", "erratic", "intermittent", "lumpy", "unclassified")
    assert set(found) == {"all", *classes, *(f"lag {lag}" for lag in range(1, 14))}
    assert sum(found[name].periods for name in classes) == found["all"].periods


def test_the_chosen_forecast_beats_seasonal_naive(stored: Result) -> None:
    chosen, naive = (stored.models[name].metrics["wape"] for name in ("chosen", "seasonal_naive"))
    assert chosen is not None and naive is not None and chosen < naive


def test_the_coverage_of_groups_is_reported_by_level(stored: Result) -> None:
    found = {level.scope: level for level in stored.level_coverage}
    assert found["total"].periods == 13
    assert "item" in found and all(level.share is not None for level in found.values())


def test_the_levels_are_every_pair_of_the_two_hierarchies() -> None:
    named = {"item_levels": {"department": 2, "category": 1}, "location_levels": {"state": 1}}
    dataset = replace(load_manifest(MANIFEST).get("synthetic-tiny"), **named)
    items, places = ["F_1_1", "F_1_2", "F_2_1", "H_1_1"], ["A_1", "A_2", "B_1"]
    keys = {"item_code": items * 3, "location_code": [place for place in places for _ in items]}
    found = {level.name: level.group.tolist() for level in levels_of(keys, dataset)}
    assert found == {
        "total": [0] * 12,
        "state": [0] * 8 + [1] * 4,
        "location": [0] * 4 + [1] * 4 + [2] * 4,
        "department": [0, 0, 1, 2] * 3,
        "state x department": [0, 0, 1, 2] * 2 + [3, 3, 4, 5],
        "location x department": [0, 0, 1, 2, 3, 3, 4, 5, 6, 6, 7, 8],
        "category": [0, 0, 0, 1] * 3,
        "state x category": [0, 0, 0, 1] * 2 + [2, 2, 2, 3],
        "location x category": [0, 0, 0, 1, 2, 2, 2, 3, 4, 4, 4, 5],
        "item": [0, 1, 2, 3] * 3,
        "state x item": [0, 1, 2, 3] * 2 + [4, 5, 6, 7],
    }
    one_store = {name: codes[:4] for name, codes in keys.items()}  # an item is a series there, and the store the total
    names = {level.name for level in levels_of(one_store, dataset)}
    assert not {"item", "state x item", "location", "state"} & names and "category" in names


def test_the_coverage_of_a_level_worked_by_hand() -> None:
    # Errors of -5 to 5 but 0, in opposite order in the first two series: their sum is 0 at every one.
    errors = np.array([value for value in range(-5, 6) if value], dtype=np.float64)
    missed = np.stack([errors, -errors, errors, np.full(10, np.nan)])
    forecast = np.full((4, 3), 10.0)
    happened = np.array([[10.0, 12, 0], [10, 9, 0], [15, 16, 5], [1, 1, 1]])
    scored = np.array([[True, True, False]] * 2 + [[True] * 3] * 2)

    def of(group: list[int]) -> Coverage:
        level = Level("level", np.array(group))
        return _level(level, np.arange(4), forecast, happened, scored, missed, (0.1, 0.5, 0.9))

    # Group 0 is 20 without width: inside in the first period, out in the second, and its third was not scored.
    # Group 1 is 5 to 15: inside, out, inside. The last series was never measured: no range, not judged.
    assert of([0, 0, 1, 2]) == Coverage("level", 5, 3 / 5)
