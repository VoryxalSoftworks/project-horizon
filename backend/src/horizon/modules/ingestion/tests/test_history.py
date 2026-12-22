"""Rules that compare a batch with what the tenant already has: master data codes and earlier committed
batches (02-data-platform §2.2)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.ingestion.domain.history import BatchProfile, history_start, superseded
from horizon.modules.ingestion.domain.quality import Finding, QualityReport, Severity, assess

DEMAND = CONTRACTS["demand_history"]
ITEMS = CONTRACTS["items"]
WEEKLY = Grain(frozenset({"item_code", "location_code"}), "week")
MONDAY = date(2026, 1, 5)
COMPARISONS = {"volume_anomaly", "distribution_shift", "stale_data"}


def week(number: int) -> date:
    return MONDAY + timedelta(weeks=number)


def demand(weeks: Sequence[int], *, quantity: float = 10.0, items: Sequence[str] = ("A",)) -> pa.Table:
    """One row per item and week."""
    rows = [
        {
            "period_start": week(number),
            "item_code": item,
            "location_code": "01",
            "quantity": quantity,
            "observation_state": "observed",
        }
        for number in weeks
        for item in items
    ]
    return pa.Table.from_pylist(rows, schema=arrow_schema(DEMAND))


def check(table: pa.Table, *, today: date, **more: Any) -> QualityReport:  # noqa: ANN401
    return assess(table, DEMAND, WEEKLY, today=today, **more)


def profile(table: pa.Table) -> BatchProfile:
    found = check(table, today=week(200)).profile
    assert found is not None
    return found


def rules(report: QualityReport) -> dict[str, Finding]:
    return {finding.rule: finding for finding in report.findings}


def codes(*values: str) -> pa.StringArray:
    return pa.array(values, pa.string())


# --- referential integrity ----------------------------------------------------------------------------------


@pytest.mark.parametrize("severity", [Severity.WARNING, Severity.BLOCKING])
def test_codes_missing_from_master_data_are_reported_with_the_tenant_severity(severity: Severity) -> None:
    table = demand([0, 1], items=("A", "B"))
    known = {"item_code": codes("A"), "location_code": codes("01")}

    report = check(table, today=week(2), known_codes=known, unknown_code_severity=severity)

    assert report.findings == (Finding("unknown_code", severity, "item_code", 2, (1, 3)),)
    assert report.blocked is (severity is Severity.BLOCKING)


def test_a_dimension_without_master_data_is_not_checked() -> None:
    known = {"item_code": codes(), "location_code": codes("02")}

    found = rules(check(demand([0]), today=week(1), known_codes=known))

    assert [(f.rule, f.column) for f in found.values()] == [("unknown_code", "location_code")]


# --- the first batch ----------------------------------------------------------------------------------------


def test_a_first_batch_raises_no_comparison_warning() -> None:
    old = check(demand([0, 1, 2]), today=week(100), earlier=())

    assert not COMPARISONS & set(rules(old))


# --- volume -------------------------------------------------------------------------------------------------


def test_a_batch_60_percent_below_the_trailing_median_is_a_volume_warning() -> None:
    items = [f"I{n}" for n in range(10)]
    earlier = [profile(demand([number], items=items)) for number in range(3)]

    small = rules(check(demand([3], items=items[:3], quantity=33.0), today=week(4), earlier=earlier))
    enough = rules(check(demand([3], items=items[:4], quantity=25.0), today=week(4), earlier=earlier))

    assert (small["volume_anomaly"].severity, small["volume_anomaly"].count) == (Severity.WARNING, 3)
    assert "volume_anomaly" not in enough


def test_volume_compares_with_the_last_8_batches_only() -> None:
    big = [profile(demand([number], items=[f"I{n}" for n in range(100)])) for number in range(3)]
    small = [profile(demand([number], items=["I0", "I1"])) for number in range(3, 11)]

    found = rules(check(demand([11], items=["I0", "I1"]), today=week(12), earlier=[*big, *small]))

    assert "volume_anomaly" not in found


# --- distribution shift -------------------------------------------------------------------------------------


def history(*quantities: float) -> list[BatchProfile]:
    return [profile(demand([number], quantity=quantity)) for number, quantity in enumerate(quantities)]


def test_a_period_total_outside_5_sigma_of_the_trailing_12_is_a_shift_warning() -> None:
    earlier = history(*[90.0, 110.0] * 6)  # mean 100, sigma 10

    outside = rules(check(demand([12], quantity=151.0), today=week(13), earlier=earlier))
    inside = rules(check(demand([12], quantity=150.0), today=week(13), earlier=earlier))

    assert outside["distribution_shift"] == Finding("distribution_shift", Severity.WARNING, "period_start", 1, (0,))
    assert "distribution_shift" not in inside


def test_only_the_12_periods_before_count_for_the_shift() -> None:
    earlier = history(*[1000.0] * 3, *[90.0, 110.0] * 6)

    found = rules(check(demand([15], quantity=200.0), today=week(16), earlier=earlier))

    assert "distribution_shift" in found


def test_periods_more_than_12_buckets_old_do_not_count_for_the_shift() -> None:
    earlier = history(*[10.0] * 6)

    found = rules(check(demand([30], quantity=200.0), today=week(31), earlier=earlier))

    assert "distribution_shift" not in found


@pytest.mark.parametrize(("periods", "warns"), [(3, False), (4, True)])
def test_a_shift_needs_4_earlier_periods(periods: int, warns: bool) -> None:
    earlier = history(*[10.0] * periods)

    found = rules(check(demand([periods], quantity=11.0), today=week(periods + 1), earlier=earlier))

    assert ("distribution_shift" in found) is warns  # sigma is 0: any difference is outside it


def test_later_committed_batches_replace_earlier_totals_in_their_window() -> None:
    earlier = [*history(*[500.0] * 4), profile(demand([0, 1, 2, 3], quantity=10.0))]

    found = rules(check(demand([4], quantity=10.0), today=week(5), earlier=earlier))

    assert "distribution_shift" not in found


def test_a_period_without_a_quantity_is_not_read_as_zero() -> None:
    gap = pa.Table.from_pylist(
        [
            {
                "period_start": week(4),
                "item_code": "A",
                "location_code": "01",
                "quantity": None,
                "observation_state": "missing",
            }
        ],
        schema=arrow_schema(DEMAND),
    )
    earlier = history(*[10.0] * 4)

    found = rules(check(gap, today=week(5), earlier=earlier))

    assert "distribution_shift" not in found


# --- freshness ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("today", "lag"), [(1, None), (2, 2), (5, 5)])
def test_history_older_than_2_buckets_after_the_batch_is_a_freshness_warning(today: int, lag: int | None) -> None:
    earlier = history(10.0)

    found = rules(check(demand([0]), today=week(today), earlier=earlier))

    stale = found.get("stale_data")
    assert stale is None if lag is None else stale == Finding("stale_data", Severity.WARNING, "period_start", lag)


def test_a_correction_of_old_periods_is_not_stale_when_newer_data_is_committed() -> None:
    earlier = history(*[10.0] * 6)

    found = rules(check(demand([0]), today=week(6), earlier=earlier))

    assert "stale_data" not in found


# --- what never happens -------------------------------------------------------------------------------------


def test_comparison_findings_are_warnings_and_never_block() -> None:
    items = [f"I{n}" for n in range(10)]
    earlier = [profile(demand([number], items=items)) for number in range(6)]

    report = check(demand([6], quantity=9999.0), today=week(20), earlier=earlier)

    assert set(rules(report)) == COMPARISONS
    assert {f.severity for f in report.findings} == {Severity.WARNING}
    assert not report.blocked


def test_a_broken_grain_is_not_compared() -> None:
    twice = pa.concat_tables([demand([20]), demand([20])])

    report = check(twice, today=week(40), earlier=history(*[10.0] * 6))

    assert not COMPARISONS & set(rules(report))
    assert report.profile is None


def test_master_data_is_compared_by_volume_alone() -> None:
    def items(count: int) -> pa.Table:
        rows = [
            {"item_code": f"I{n}", "description": "x", "uom": "UN", "lifecycle_status": "active"} for n in range(count)
        ]
        return pa.Table.from_pylist(rows, schema=arrow_schema(ITEMS))

    first = assess(items(10), ITEMS, None, today=week(0))
    assert first.profile is not None
    report = assess(items(1), ITEMS, None, today=week(50), earlier=[first.profile])

    assert [f.rule for f in report.findings] == ["volume_anomaly"]


@pytest.mark.parametrize(
    ("first", "bucket", "expected"),
    [
        (week(20), "week", week(8)),
        (date(2026, 3, 1), "month", date(2025, 3, 1)),
        (date(1, 1, 1), "month", date(1, 1, 1)),  # an ERP's empty date
        (date(1, 1, 1), "week", date(1, 1, 1)),
        (date(1, 1, 3), "day", date(1, 1, 1)),
    ],
)
def test_the_history_starts_12_buckets_before_and_never_before_year_1(first: date, bucket: str, expected: date) -> None:
    assert history_start(first, bucket) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize("huge", [float("inf"), float("nan"), 1.7e308])
def test_a_total_that_is_not_a_finite_number_is_left_out(huge: float) -> None:
    report = check(demand([0], quantity=huge, items=("A", "B")), today=week(1))

    assert report.profile is not None
    assert report.profile.totals == {}


# --- what is read ----------------------------------------------------------------------------------------- #


def test_a_batch_that_newer_ones_replaced_adds_no_totals() -> None:
    newest_first = [
        (week(4), week(12)),  # the last one sent
        (week(0), week(8)),  # keeps weeks 0 to 3
        (week(2), week(6)),  # inside the two above
        (week(0), week(8)),  # the same as the second
    ]

    assert superseded(newest_first, since=week(0)) == [False, False, True, True]


def test_only_the_periods_that_are_compared_keep_a_batch() -> None:
    newest_first = [(week(10), week(20)), (week(0), week(15)), (week(0), week(5))]

    assert superseded(newest_first, since=week(10)) == [False, True, True]
