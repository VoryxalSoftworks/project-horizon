"""Comparing two results of the same dataset across commits (testing-strategy §5 thresholds)."""

from dataclasses import replace

import pytest

from horizon.benchmarks.compare import compare, is_judged, outside_band
from horizon.benchmarks.results import Coverage, ModelResult, Result, Split

METRICS: dict[str, float | None] = {
    "wape": 0.5,
    "bias": -0.02,
    "mase": 0.9,
    "pinball": 0.2,
    "coverage_80": 0.8,
    "absolute_error": 1000.0,
    "share_forecast_above_zero": 0.7,
}


def result(commit: str, **changes: float | None) -> Result:
    return Result(
        format_version=1,
        dataset="synthetic-tiny",
        dataset_sha256="a" * 64,
        entry_sha256="b" * 64,
        seed=42,
        commit=commit,
        dirty=False,
        uv_lock_sha256="c" * 64,
        created_at="2026-12-10T00:00:00+00:00",
        host={"python": "3.12"},
        split=Split(test_start="2026-08-31", horizon=13, season_length=52, series=200, train_periods=91),
        quantiles=(0.1, 0.5, 0.9),
        models={"seasonal_naive": ModelResult(metrics={**METRICS, **changes}, seconds=0.1)},
    )


def flagged(base: Result, head: Result) -> set[str]:
    return {c.metric for c in compare(base, head) if c.flagged}


def test_a_two_percent_wape_regression_is_flagged() -> None:
    assert flagged(result("base"), result("head", wape=0.51)) == {"wape"}


def test_a_half_percent_wape_change_is_not_flagged() -> None:
    assert flagged(result("base"), result("head", wape=0.5025)) == set()


def test_improvements_are_never_flagged() -> None:
    assert flagged(result("base"), result("head", wape=0.4, pinball=0.1)) == set()


def test_pinball_regression_is_flagged() -> None:
    assert flagged(result("base"), result("head", pinball=0.21)) == {"pinball"}


def test_a_gated_metric_rising_from_zero_is_flagged() -> None:
    assert flagged(result("base", wape=0.0), result("head", wape=0.5)) == {"wape"}


def test_coverage_outside_75_to_85_percent_is_flagged() -> None:
    assert flagged(result("base"), result("head", coverage_80=0.7)) == {"coverage_80"}
    assert flagged(result("base"), result("head", coverage_80=0.86)) == {"coverage_80"}


def test_the_chosen_forecast_is_judged_by_class_and_lag_except_on_the_ci_sample() -> None:
    scopes = (
        Coverage("all", 2600, 0.86),
        Coverage("smooth", 2000, 0.75),
        Coverage("lumpy", 200, 0.86),
        Coverage("erratic", 199, 0.1),  # too few periods to judge
        Coverage("unclassified", 0, None),
        Coverage("lag 3", 200, 0.7),
    )
    sample = replace(result("head"), chosen_coverage=scopes)
    assert [scope.scope for scope in outside_band(sample)] == ["all"]
    assert [scope.scope for scope in outside_band(replace(sample, dataset="m5-ca1-weekly"))] == [
        "all",
        "lumpy",
        "lag 3",
    ]
    assert outside_band(result("head")) == []  # a result without `--chosen`


def test_a_level_outside_the_band_is_marked() -> None:
    levels = (Coverage("item", 5000, 0.7), Coverage("location", 260, 0.8))
    large = replace(result("head"), dataset="m5-weekly", level_coverage=levels)
    assert [scope.scope for scope in outside_band(large)] == ["item"]


def test_a_level_with_fewer_than_200_cells_is_reported_as_not_judged() -> None:
    few, enough = Coverage("total", 199, 0.1), Coverage("category", 200, 0.8)
    large = replace(result("head"), dataset="m5-weekly", level_coverage=(few, enough))
    assert outside_band(large) == []
    assert (is_judged(large, few), is_judged(large, enough)) == (False, True)
    assert not is_judged(result("head"), enough)  # the CI sample


def test_every_metric_is_reported_with_its_relative_change() -> None:
    changes = {c.metric: c for c in compare(result("base"), result("head", mase=0.99))}
    assert set(changes) == set(METRICS)
    assert changes["mase"].relative == pytest.approx(0.1)
    assert changes["wape"].relative == pytest.approx(0.0)


def test_a_metric_missing_on_one_side_has_no_relative_change() -> None:
    changes = {c.metric: c for c in compare(result("base", wape=None), result("head"))}
    assert changes["wape"].relative is None and not changes["wape"].flagged


def test_results_on_different_data_are_not_comparable() -> None:
    other = replace(result("head"), dataset_sha256="d" * 64)
    with pytest.raises(ValueError, match="different data"):
        compare(result("base"), other)


def test_the_intermittent_breakout_is_gated_like_the_whole() -> None:
    base = result("a" * 40, intermittent_wape=0.6, intermittent_coverage_80=0.8)
    head = result("b" * 40, intermittent_wape=0.62, intermittent_coverage_80=0.6)
    assert flagged(base, head) == {"intermittent_wape", "intermittent_coverage_80"}
