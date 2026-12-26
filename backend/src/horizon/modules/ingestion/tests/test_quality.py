"""Data quality of a staged table: one test per rule, severities, and the counts per series."""

from __future__ import annotations

import random
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.ingestion.domain import quality
from horizon.modules.ingestion.domain.quality import Severity, assess

DEMAND = CONTRACTS["demand_history"]
WEEKLY = Grain(frozenset({"item_code", "location_code"}), "week")
MONDAY = date(2026, 1, 5)
TODAY = date(2026, 12, 11)


def row(week: int, quantity: float | None = 3.0, state: str = "observed", **change: Any) -> dict[str, Any]:  # noqa: ANN401
    base = {
        "period_start": MONDAY + timedelta(weeks=week),
        "item_code": "A",
        "location_code": "01",
        "quantity": quantity,
        "observation_state": state,
    }
    return base | change


def demand(*rows: dict[str, Any]) -> pa.Table:
    return pa.Table.from_pylist(list(rows), schema=arrow_schema(DEMAND))


def found(table: pa.Table, grain: Grain = WEEKLY) -> dict[tuple[str, str | None], tuple[str, int]]:
    report = assess(table, DEMAND, grain, today=TODAY)
    return {(f.rule, f.column): (f.severity.value, f.count) for f in report.findings}


def test_a_clean_table_has_no_findings() -> None:
    report = assess(demand(row(0), row(1), row(2)), DEMAND, WEEKLY, today=TODAY)

    assert report.findings == () and not report.blocked
    assert report.rows == 3


@pytest.mark.parametrize(
    ("table", "rule", "column"),
    [
        (demand(row(0), row(0)), "duplicate_at_grain", None),
        (demand(row(0), row(1, location_code=None)), "grain_key_missing", "location_code"),
        (demand(row(0), row(1, channel_code="WEB")), "outside_grain", "channel_code"),
        (demand(row(0), row(1, period_start=date(2026, 1, 14))), "period_off_bucket", "period_start"),
        (demand(row(0), row(1, state="unknown")), "not_allowed", "observation_state"),
        (demand(row(0), row(1, quantity=None)), "quantity_required", "quantity"),
        (demand(row(0), row(1, quantity=0, state="missing")), "missing_has_quantity", "quantity"),
        (demand(row(0), row(1, period_start=date(2026, 12, 14))), "future_period", "period_start"),
    ],
)
def test_grain_contract_and_future_rules_block(table: pa.Table, rule: str, column: str | None) -> None:
    report = assess(table, DEMAND, WEEKLY, today=TODAY)

    assert report.blocked
    finding = next(f for f in report.findings if f.rule == rule)
    assert (finding.column, finding.severity, finding.count) == (column, Severity.BLOCKING, 1)
    assert finding.first_rows == (1,)


def test_the_current_period_is_not_in_the_future() -> None:
    assert not assess(demand(row(48)), DEMAND, WEEKLY, today=MONDAY + timedelta(weeks=48)).blocked


def test_a_gap_is_a_warning_and_does_not_block() -> None:
    table = demand(row(0), row(1, quantity=None, state="missing"), row(4))

    assert found(table) == {("gaps", "period_start"): ("warning", 3)}
    assert not assess(table, DEMAND, WEEKLY, today=TODAY).blocked


def test_a_negative_quantity_is_information() -> None:
    assert found(demand(row(0), row(1, quantity=-2.0))) == {("negative_quantity", "quantity"): ("info", 1)}


def test_a_repeated_business_key_blocks_master_data() -> None:
    contract = CONTRACTS["channels"]
    table = pa.Table.from_pylist(
        [{"channel_code": "WEB", "name": "Web"}, {"channel_code": "WEB", "name": "Site"}], schema=arrow_schema(contract)
    )

    report = assess(table, contract, None, today=TODAY)

    assert report.blocked and [f.rule for f in report.findings] == ["duplicate_key"]
    assert report.totals is None and report.series == ()


def test_a_fact_batch_without_a_grain_is_blocked() -> None:
    report = assess(demand(row(0)), DEMAND, None, today=TODAY)

    assert report.blocked and [f.rule for f in report.findings] == ["grain_undeclared"]


def test_recorded_zeros_missing_periods_and_stockouts_are_counted_apart() -> None:
    table = demand(
        row(0),
        row(1, quantity=0.0),  # a recorded zero
        row(2, quantity=1.0, state="censored"),  # a stockout
        row(3, quantity=None, state="missing"),
        # week 4 has no row: missing too, never zero
        row(5),
        row(0, item_code="B", quantity=-0.0),  # what "-0" reads as
    )

    report = assess(table, DEMAND, WEEKLY, today=TODAY)

    a, b = report.series
    assert a.keys == {"item_code": "A", "location_code": "01"}
    assert (a.first_period, a.last_period) == (MONDAY, MONDAY + timedelta(weeks=5))
    assert (a.periods, a.observed, a.zeros, a.censored, a.missing, a.longest_gap) == (6, 3, 1, 1, 2, 2)
    assert (b.periods, b.observed, b.zeros, b.censored, b.missing, b.longest_gap) == (1, 1, 1, 0, 0, 0)
    totals = report.totals
    assert totals is not None
    assert (totals.series, totals.series_with_gaps) == (2, 1)
    assert (totals.periods, totals.observed, totals.zeros, totals.censored, totals.missing) == (7, 4, 2, 1, 2)


def test_missing_rows_at_either_end_count_as_a_gap() -> None:
    missing: dict[str, Any] = {"quantity": None, "state": "missing"}
    table = demand(row(0, **missing), row(1, **missing), row(2), row(3, **missing), row(0, item_code="B", **missing))

    a, b = assess(table, DEMAND, WEEKLY, today=TODAY).series

    assert (a.periods, a.missing, a.longest_gap) == (4, 3, 2)
    assert (b.periods, b.missing, b.longest_gap) == (1, 1, 1)


@pytest.mark.parametrize(
    ("bucket", "periods", "expected"),
    [
        ("day", [date(2023, 12, 31), date(2024, 3, 1)], 62),  # 2024 is a leap year
        ("week", [date(1969, 12, 29), date(1970, 1, 12)], 3),
        ("month", [date(2025, 11, 1), date(2026, 2, 1)], 4),
    ],
)
def test_each_bucket_counts_its_own_periods(bucket: Any, periods: list[date], expected: int) -> None:  # noqa: ANN401
    table = demand(*(row(0, period_start=period) for period in periods))

    (series,) = assess(table, DEMAND, Grain(WEEKLY.keys, bucket), today=TODAY).series

    assert (series.periods, series.missing, series.longest_gap) == (expected, expected - 2, expected - 2)


@pytest.mark.parametrize("change", [{}, {"item_code": "x" * 5000}, {"item_code": "A\x00"}, {"item_code": None}])
def test_counts_need_a_sound_grain(change: dict[str, Any]) -> None:
    report = assess(demand(row(0), row(0, **change), row(2)), DEMAND, WEEKLY, today=TODAY)

    assert report.blocked and report.totals is None and report.series == ()


def test_the_worst_series_come_first_and_the_totals_cover_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(quality, "MAX_SERIES", 2)
    table = demand(
        row(0, item_code="none"),
        *(row(week, item_code="two") for week in (0, 3)),
        *(row(week, item_code="five") for week in (0, 6)),
    )

    report = assess(table, DEMAND, WEEKLY, today=TODAY)

    assert [series.keys["item_code"] for series in report.series] == ["five", "two"]
    assert report.totals is not None
    assert (report.totals.series, report.totals.missing) == (3, 7)


@pytest.mark.parametrize("seed", range(20))
def test_the_states_of_every_series_add_up_to_its_periods(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data
    rows = []
    expected: dict[tuple[str, str], dict[int, str]] = defaultdict(dict)
    for item in "ABCDE":
        for location in ("01", "02"):
            for week in rng.sample(range(40), rng.randint(1, 30)):
                state = rng.choice(["observed", "zero", "censored", "missing"])
                quantity = {"observed": 4.0, "zero": 0.0, "censored": 1.0, "missing": None}[state]
                name = "observed" if state == "zero" else state
                rows.append(row(week, quantity, name, item_code=item, location_code=location))
                expected[(item, location)][week] = state
    rng.shuffle(rows)

    report = assess(demand(*rows), DEMAND, WEEKLY, today=TODAY)

    assert len(report.series) == len(expected)
    for series in report.series:
        states = expected[(series.keys["item_code"], series.keys["location_code"])]
        line = [states.get(week, "missing") for week in range(min(states), max(states) + 1)]
        gaps = "".join("x" if state == "missing" else " " for state in line).split()
        assert series.observed + series.censored + series.missing == series.periods == len(line)
        assert (series.zeros, series.censored, series.missing) == tuple(
            line.count(state) for state in ("zero", "censored", "missing")
        )
        assert series.longest_gap == max(map(len, gaps), default=0)


def test_a_report_never_carries_a_value_outside_the_series() -> None:
    table = demand(row(0, item_code="SECRET"), row(0, item_code="SECRET"), row(1, channel_code="SECRET"))

    assert "SECRET" not in str([f.as_dict() for f in assess(table, DEMAND, WEEKLY, today=TODAY).findings])


@pytest.mark.parametrize("severity", [Severity.WARNING, Severity.BLOCKING])
def test_unknown_codes_of_item_locations_are_reported(severity: Severity) -> None:
    contract = CONTRACTS["item_locations"]
    rows = [{"item_code": item, "location_code": place, "lead_time_days": 5.0} for item, place in ("AX", "BX", "AY")]
    table = pa.Table.from_pylist(rows, schema=arrow_schema(contract))
    known = {"item_code": pa.array(["A"]), "location_code": pa.array(["X"]), "customer_code": pa.array(["1"])}

    report = assess(table, contract, None, today=TODAY, known_codes=known, unknown_code_severity=severity)

    found = [(f.rule, f.column, f.severity, f.first_rows) for f in report.findings]
    assert found == [("unknown_code", "item_code", severity, (1,)), ("unknown_code", "location_code", severity, (2,))]
    assert report.blocked == (severity is Severity.BLOCKING)
    nothing = {"item_code": pa.array([], pa.string())}  # no items loaded: nothing to compare with
    assert assess(table, contract, None, today=TODAY, known_codes=nothing).findings == ()
