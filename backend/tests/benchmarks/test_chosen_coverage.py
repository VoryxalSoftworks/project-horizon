"""The interval of what a run would publish, on the CI sample (issue #28).

Only the whole is judged here. A class of the sample has too few series to judge: with seed 42 its lumpy class, 36
series, is covered 88.5 % of the time, and with four other seeds 82.4 to 82.8 %. Classes and lags are judged on
`m5-ca1-weekly` (docs/03-engineering/testing-strategy.md §5)."""

from pathlib import Path

import pytest

from horizon.benchmarks.compare import COVERAGE_BAND
from horizon.benchmarks.manifest import load_manifest
from horizon.benchmarks.results import Result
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
