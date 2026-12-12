"""The data readiness score (02-data-platform §2.5): the stats of a demand snapshot and the score over them."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, timedelta

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.ingestion.domain.quality import assess
from horizon.modules.ingestion.domain.readiness import ReadinessStats, SnapshotProfiler, score

DEMAND = CONTRACTS["demand_history"]
WEEKLY = Grain(frozenset({"item_code", "location_code"}), "week")
MONDAY = date(2026, 1, 5)


def week(number: int) -> date:
    return MONDAY + timedelta(weeks=number)


def demand(*rows: tuple[int, str, str, str]) -> pa.Table:
    """(week, item, location, state) rows."""
    return pa.Table.from_pylist(
        [
            {
                "period_start": week(number),
                "item_code": item,
                "location_code": location,
                "quantity": None if state == "missing" else 1.0,
                "observation_state": state,
            }
            for number, item, location, state in rows
        ],
        schema=arrow_schema(DEMAND),
    )


# one year of weeks, everything else perfect: 52 of 104 weeks
YEAR = ReadinessStats(
    first_period=week(0),
    last_period=week(51),
    series=2,
    periods=104,
    missing=0,
    items_with_history=2,
    active_items=2,
)


def parts(stats: ReadinessStats, *, at: int = 52) -> dict[str, float | None]:
    """The parts of the score in week `at`."""
    return {part.name: part.value for part in score(stats, "week", week(at)).parts}


def test_the_score_is_the_weighted_sum_of_its_parts() -> None:
    result = score(YEAR, "week", week(52))

    assert [(p.name, p.weight, p.value) for p in result.parts] == [
        ("history_length", 30, 0.5),
        ("coverage", 25, 1.0),
        ("gaps", 25, 1.0),
        ("freshness", 20, 1.0),
    ]
    assert result.score == 85


@pytest.mark.parametrize(
    ("bucket", "last", "expected"),
    [("week", week(103), 1.0), ("week", week(300), 1.0), ("month", date(2026, 6, 1), 0.25)],
)
def test_history_length_targets_two_years(bucket: str, last: date, expected: float) -> None:
    stats = replace(YEAR, first_period=date(2026, 1, 1) if bucket == "month" else week(0), last_period=last)

    result = score(stats, bucket, last)  # type: ignore[arg-type]

    assert result.parts[0].value == expected


def test_coverage_is_left_out_and_reweighted_without_master_items() -> None:
    result = score(replace(YEAR, active_items=0, items_with_history=0), "week", week(52))

    assert result.parts[1].value is None
    assert result.score == 80  # (30 × 0.5 + 25 + 20) / 75


def test_coverage_is_the_share_of_active_items_with_history() -> None:
    assert parts(replace(YEAR, active_items=8))["coverage"] == 0.25


@pytest.mark.parametrize(("missing", "expected"), [(0, 1.0), (10, 0.5), (20, 0.0), (60, 0.0)])
def test_20_percent_of_missing_periods_leaves_nothing_for_gaps(missing: int, expected: float) -> None:
    assert parts(replace(YEAR, periods=100, missing=missing))["gaps"] == expected


@pytest.mark.parametrize(("lag", "expected"), [(0, 1.0), (1, 1.0), (2, 2 / 3), (3, 1 / 3), (4, 0.0), (90, 0.0)])
def test_freshness_falls_with_each_bucket_of_lag(lag: int, expected: float) -> None:
    value = parts(YEAR, at=51 + lag)["freshness"]

    assert value == pytest.approx(expected)


def test_no_rows_have_no_score() -> None:
    empty = SnapshotProfiler(WEEKLY).finish(pa.array([], pa.string()))

    assert empty.periods == 0
    assert score(empty, "week", week(1)).score is None


@pytest.mark.parametrize("seed", range(5))
def test_profile_counts_match_assess_over_the_same_rows(seed: int) -> None:
    chance = random.Random(seed)  # noqa: S311 - repeatable test data
    rows = [
        (number, item, location, chance.choice(["observed", "observed", "censored", "missing"]))
        for item in ("A", "B", "C")
        for location in ("01", "02")
        for number in range(30)
        if chance.random() < 0.7
    ]
    chance.shuffle(rows)
    totals = assess(demand(*rows), DEMAND, WEEKLY, today=week(40)).totals
    assert totals is not None

    profiler = SnapshotProfiler(WEEKLY)
    for start in range(0, len(rows), 17):  # as if the snapshot had one file for every 17 rows
        profiler.add(demand(*rows[start : start + 17]))
    stats = profiler.finish(pa.array(["A", "B", "Z"], pa.string()))

    assert (stats.series, stats.periods, stats.missing) == (totals.series, totals.periods, totals.missing)
    assert (stats.first_period, stats.last_period) == (week(min(r[0] for r in rows)), week(max(r[0] for r in rows)))
    assert (stats.items_with_history, stats.active_items) == (2, 3)


def test_the_running_state_holds_one_row_per_series_whatever_the_history() -> None:
    profiler = SnapshotProfiler(WEEKLY)

    for number in range(200):
        profiler.add(demand((number, "A", "01", "observed"), (number, "B", "01", "observed")))

    assert profiler.rows_held == 2
