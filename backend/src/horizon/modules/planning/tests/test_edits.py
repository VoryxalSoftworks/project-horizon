"""What an edit does to numbers, and which edits meet, without a database (issue #431)."""

from datetime import date

import pytest

from horizon.modules.planning.domain.edits import (
    Basis,
    Change,
    Lines,
    Operation,
    Span,
    Totals,
    check_demand_type,
    effect,
    overlap,
    span,
)
from horizon.modules.planning.domain.errors import DemandTypeRequired, InvalidAdjustment, NothingToSpread
from horizon.modules.planning.domain.grid import OUTSIDE, Bucket, Filter, Hierarchy, Level

JAN, FEB = date(2027, 1, 4), date(2027, 2, 1)
# Item A is under brand B, in line L; item C under brand D, in line L too. N is under no node.
PRODUCT = Lines({"A": {2: "B", 3: "L"}, "C": {2: "D", 3: "L"}}, {"B": {2: "B", 3: "L"}, "D": {2: "D", 3: "L"}})
LINES = {hierarchy: Lines({}, {}) for hierarchy in Hierarchy} | {Hierarchy.PRODUCT: PRODUCT}


def change(
    *scope: Filter,
    first: date = JAN,
    last: date = FEB,
    kind: str | None = None,
    operation: Operation = Operation.SCALE,
    value: float = 2,
) -> Change:
    return Change(operation, value, scope, first, last, kind)


def at(level: int, *codes: str, hierarchy: Hierarchy = Hierarchy.PRODUCT) -> Filter:
    return Filter(Level(hierarchy, level), codes)


@pytest.mark.parametrize(
    ("one", "other", "meet"),
    [
        (at(1, "A"), at(1, "A"), True),
        (at(1, "A"), at(1, "C"), False),
        (at(1, "A"), at(2, "B"), True),
        (at(1, "A"), at(2, "D"), False),
        (at(1, "A", "C"), at(2, "D"), True),
        (at(2, "B"), at(3, "L"), True),
        (at(2, "B"), at(2, "D"), False),
        (at(1, "N"), at(2, OUTSIDE), True),
        (at(1, "A"), at(3, OUTSIDE), False),
        (at(2, OUTSIDE), at(3, OUTSIDE), True),
        (at(2, OUTSIDE), at(3, "L"), False),
        (at(1, "A"), at(1, "L0", hierarchy=Hierarchy.LOCATION), True),
    ],
)
def test_scopes_meet_where_one_holds_the_other(one: Filter, other: Filter, meet: bool) -> None:
    assert overlap(change(one), change(other), LINES) is meet
    assert overlap(change(other), change(one), LINES) is meet
    assert overlap(change(), change(one), LINES)


def test_edits_of_other_periods_or_types_do_not_meet() -> None:
    assert not overlap(change(last=JAN), change(first=FEB), LINES)
    assert overlap(change(last=FEB), change(first=FEB), LINES)
    assert not overlap(change(kind="order"), change(kind="shipment"), LINES)
    assert overlap(change(kind="order"), change(kind="order"), LINES)


def test_an_edit_multiplies_what_is_there() -> None:
    totals = Totals(series=10, current=200, statistical=100, selling=7, forecast=9)
    for operation, value, after in (
        (Operation.SET_TOTAL, 50, 50),
        (Operation.DELTA, -50, 150),
        (Operation.SCALE, 3, 600),
    ):
        found = effect(change(operation=operation, value=value), totals)
        assert (found.before, found.after, found.factor) == (200, after, after / 200)
        assert (found.basis, found.changed, found.at_zero) == (Basis.CONSENSUS, 7, 3)
    with pytest.raises(InvalidAdjustment):
        effect(change(operation=Operation.DELTA, value=-201), totals)


def test_a_scope_at_zero_starts_from_the_forecast() -> None:
    zeroed = Totals(series=10, current=1e-13, statistical=100, selling=0, forecast=9)
    found = effect(change(operation=Operation.SET_TOTAL, value=50), zeroed)
    assert (found.basis, found.factor, found.before, found.changed) == (Basis.STATISTICAL, 0.5, 0, 9)
    for operation, value in ((Operation.SCALE, 2), (Operation.SET_TOTAL, 0), (Operation.DELTA, 0)):
        with pytest.raises(NothingToSpread):
            effect(change(operation=operation, value=value), zeroed)
    with pytest.raises(NothingToSpread):
        effect(change(operation=Operation.SET_TOTAL, value=50), Totals(3, 0, 0, 0, 0))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 1e16, -1])
def test_a_value_out_of_range_is_refused(value: float) -> None:
    with pytest.raises(InvalidAdjustment):
        change(value=value)


def test_a_span_is_the_periods_that_start_in_it() -> None:
    assert span(None, None, JAN, 8, Bucket.WEEK) == Span(0, 8)
    assert span(date(2027, 1, 5), date(2027, 1, 31), JAN, 8, Bucket.WEEK) == Span(1, 3)
    assert span(FEB, None, date(2027, 1, 1), 3, Bucket.MONTH) == Span(1, 2)
    with pytest.raises(InvalidAdjustment):
        span(date(2027, 1, 5), date(2027, 1, 6), JAN, 8, Bucket.WEEK)


def test_several_demand_types_are_told_apart() -> None:
    both = frozenset({"order", "shipment"})
    assert check_demand_type(both, "order") == "order"
    with pytest.raises(DemandTypeRequired, match="order, shipment"):
        check_demand_type(both, None)
    for types in (frozenset({""}), frozenset({"order"})):
        assert check_demand_type(types, None) is None
        with pytest.raises(InvalidAdjustment):
            check_demand_type(types, "shipment")
