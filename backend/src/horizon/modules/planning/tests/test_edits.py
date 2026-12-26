"""What an edit does to numbers, and which edits meet, without a database (issue #431)."""

from dataclasses import replace
from datetime import UTC, date, datetime
from uuid import UUID

import pytest

from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import (
    FOLD_ROWS,
    ZERO,
    Basis,
    Change,
    Edit,
    EditStatus,
    Effect,
    Lines,
    Operation,
    Progress,
    Rule,
    Span,
    Totals,
    built_on,
    check_periods,
    effect,
    needs_fold,
    overlap,
    span,
    to_carry,
    tolerance,
)
from horizon.modules.planning.domain.errors import InvalidAdjustment, NothingToSpread, PeriodsGone
from horizon.modules.planning.domain.grid import OUTSIDE, Bucket, Filter, Hierarchy, Level
from horizon.modules.planning.infrastructure.edit_reads import Slice, split

JAN, FEB = date(2027, 1, 4), date(2027, 2, 1)
# Item A is under brand B, in line L; item C under brand D, in line L too. N is under no node.
PRODUCT = Lines({"A": {2: "B", 3: "L"}, "C": {2: "D", 3: "L"}}, {"B": {2: "B", 3: "L"}, "D": {2: "D", 3: "L"}})
LINES = {hierarchy: Lines({}, {}) for hierarchy in Hierarchy} | {Hierarchy.PRODUCT: PRODUCT}


def change(
    *scope: Filter,
    first: date = JAN,
    last: date = FEB,
    kind: DemandType | None = None,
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
    assert not overlap(change(kind=DemandType.ORDER), change(kind=DemandType.SHIPMENT), LINES)
    assert overlap(change(kind=DemandType.ORDER), change(kind=DemandType.ORDER), LINES)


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


def test_slices_cover_every_series_once() -> None:
    assert split("A", "B", 200, 100) == [Slice("A", "B")]
    parts = split("A", "A", 250, 100)
    assert [(one.part, one.parts) for one in parts] == [(0, 3), (1, 3), (2, 3)]
    assert len({one.name for one in (*parts, Slice("A", "A"), Slice("A", "B"))}) == 5


def test_totals_are_those_of_their_parts() -> None:
    parts = [Totals(3, 0.1, 1, 2, 3), Totals(4, 0.2, 2, 4, 1)]
    assert Totals.of(parts) == Totals(7, 0.1 + 0.2, 3, 6, 4)
    assert Totals.of([]) == Totals(0, 0, 0, 0, 0)


def test_all_that_there_is_can_be_taken_away() -> None:
    for current in (1234.4999999999998, 1234.5, 1234.5000000000002):  # the same sum, added up in another order
        found = effect(change(operation=Operation.DELTA, value=-1234.5), Totals(1, current, 1, 1, 1))
        assert (found.after, found.factor) == (0, 0)
    with pytest.raises(InvalidAdjustment, match="more than there is"):
        effect(change(operation=Operation.DELTA, value=-1234.5001), Totals(1, 1234.5, 1, 1, 1))


def test_an_edit_may_change_the_design_limit() -> None:
    assert effect(change(), Totals(2_000_001, 1, 1, 2_000_000, 0)).changed == 2_000_000
    with pytest.raises(InvalidAdjustment, match="2000000 series"):
        effect(change(), Totals(2_000_001, 1, 1, 2_000_001, 0))


def test_a_scope_at_zero_starts_from_the_forecast() -> None:
    zeroed = Totals(series=10, current=1e-13, statistical=100, selling=0, forecast=9)
    found = effect(change(operation=Operation.SET_TOTAL, value=50), zeroed)
    assert (found.basis, found.factor, found.before, found.changed) == (Basis.STATISTICAL, 0.5, 0, 9)
    for operation, value in ((Operation.SCALE, 2), (Operation.SET_TOTAL, 0), (Operation.DELTA, 0)):
        with pytest.raises(NothingToSpread):
            effect(change(operation=operation, value=value), zeroed)
    with pytest.raises(NothingToSpread):
        effect(change(operation=Operation.SET_TOTAL, value=50), Totals(3, 0, 0, 0, 0))


# Three products have 60, 40 and 0, and sold 100, 100 and 200 (05-planning-engine §5.1).
THREE = Totals(series=3, current=100, statistical=100, selling=2, forecast=2, sold=400, sellers=3, both=2)


def by(rule: Rule, operation: Operation = Operation.SET_TOTAL, value: float = 200) -> Change:
    periods = 13 if rule is Rule.REFERENCE else None
    return replace(change(operation=operation, value=value), rule=rule, reference_periods=periods)


def test_equal_and_reference_share_between_series_and_keep_the_shape() -> None:
    found = effect(by(Rule.EQUAL), THREE, [75, 25])
    assert found.basis is Basis.EQUAL and found.shares == pytest.approx((50, 50 / 3))  # what each product gets
    assert (found.changed, found.from_zero, found.to_zero, found.at_zero) == (3, 1, 0, 0)
    found = effect(by(Rule.REFERENCE), THREE, [100])
    assert found.basis is Basis.HISTORY and found.shares == (0.5,)  # 50, 50 and 100
    assert effect(by(Rule.REFERENCE, Operation.DELTA, 100), THREE, [100]).shares == (0.25,)  # 25, 25 and 50 more
    assert effect(by(Rule.EQUAL), replace(THREE, current=0, selling=0, both=0, statistical=0), [0, 0]).shares == (
        pytest.approx((100 / 3, 100 / 3))
    )


def test_what_sold_nothing_goes_to_zero_under_a_total_only() -> None:
    totals = replace(THREE, sellers=2, both=1)  # one of those that sell now sold nothing then
    found = effect(by(Rule.REFERENCE), totals, [100])
    assert (found.changed, found.from_zero, found.to_zero, found.at_zero) == (3, 1, 1, 0)
    found = effect(by(Rule.REFERENCE, Operation.DELTA, 5), totals, [100])
    assert (found.changed, found.from_zero, found.to_zero, found.at_zero) == (2, 1, 0, 0)
    for rule in Rule:
        found = effect(by(rule, value=0), totals, [100])
        assert (found.changed, found.from_zero, found.to_zero, found.at_zero) == (2, 0, 2, 1)


def test_the_proportional_rule_falls_back_in_order() -> None:
    asked, zero = by(Rule.PROPORTIONAL), replace(THREE, current=0, selling=0, both=0)
    assert effect(asked, THREE).basis is Basis.CONSENSUS
    assert effect(asked, zero).basis is Basis.STATISTICAL
    zero = replace(zero, statistical=0, forecast=0)
    assert effect(asked, zero, [0]).basis is Basis.HISTORY
    never = replace(zero, sold=0, sellers=0)
    assert effect(asked, never, [0]).basis is Basis.EQUAL
    for one, totals in (
        (by(Rule.REFERENCE), never),  # it was chosen by name
        (by(Rule.PROPORTIONAL, Operation.SCALE, 2), zero),
        (change(operation=Operation.SET_TOTAL, value=200), zero),  # an edit from before there were rules
        (by(Rule.EQUAL), Totals(0, 0, 0, 0, 0)),
    ):
        with pytest.raises(NothingToSpread):
            effect(one, totals, [0])


@pytest.mark.parametrize("rule", [Rule.EQUAL, Rule.REFERENCE])
def test_a_rule_between_series_only_gives(rule: Rule) -> None:
    for operation, value in ((Operation.SCALE, 2), (Operation.DELTA, -1)):
        with pytest.raises(InvalidAdjustment):
            by(rule, operation, value)
    with pytest.raises(InvalidAdjustment, match="reference_periods"):
        replace(by(rule), reference_periods=None if rule is Rule.REFERENCE else 4)


def test_a_replay_knows_how_large_the_totals_were() -> None:
    down = effect(by(Rule.PROPORTIONAL, value=9e11), replace(THREE, current=1e12), [])
    again = Effect.recorded(by(Rule.PROPORTIONAL, value=9e11), down.basis, down.shares, 2, down.after - down.before)
    assert (again.before, again.after) == pytest.approx((1e12, 9e11))
    assert Effect.recorded(by(Rule.EQUAL, value=5), Basis.EQUAL, (1.0,), 3, -95).before == 100


def test_rows_may_be_off_by_what_rounding_leaves() -> None:
    assert tolerance(0, 1e9) == tolerance(5, 0) == 0.01
    assert tolerance(1e12, 5) == 1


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


def test_an_undo_takes_back_more_than_an_edit_may_ask() -> None:
    assert change(operation=Operation.UNDO, value=-1e17).value == -1e17
    with pytest.raises(InvalidAdjustment):
        change(operation=Operation.DELTA, value=-1e17)


def test_zero_grows_with_the_largest_edit() -> None:
    assert Progress().zero == ZERO and Progress(largest=1e13).zero == pytest.approx(0.01)


def test_an_undo_is_not_spread() -> None:
    undo = change(operation=Operation.UNDO, value=-5)
    with pytest.raises(InvalidAdjustment):
        effect(undo, Totals(1, 10, 10, 1, 1))


def later(*undoes: int | None) -> list[Edit]:
    """The edits 2, 3 and so on, each an undo of the edit named or none."""
    none = (EditStatus.APPLIED, 1, 1.0, None, None)
    made = datetime(2027, 1, 4, tzinfo=UTC)
    return [
        Edit(UUID(int=seq), UUID(int=0), seq, seq - 1, change(), "A test", "ana", made, *none, one)
        for seq, one in enumerate(undoes, start=2)
    ]


@pytest.mark.parametrize(
    ("undoes", "standing"),
    [
        ((), []),
        ((None, None), [2, 3]),
        ((None, 2), []),
        ((None, 2, 3), [2]),  # the undo of the undo: the edit is back
        ((None, 2, 3, 4), []),
        ((None, 2, 3, 2, 5), [2]),
        ((None, None, 3, 2), []),
        ((None, None, 3), [2]),
        ((1,), [2]),  # an undo of the edit itself, or of one before it, changed what was there
        ((None, 1), [2, 3]),
    ],
)
def test_an_edit_and_its_undo_leave_nothing_to_stand_on(undoes: tuple[int | None, ...], standing: list[int]) -> None:
    assert [edit.seq for edit in built_on(later(*undoes))] == standing


def test_edits_are_folded_when_reads_feel_them() -> None:
    assert not needs_fold(FOLD_ROWS, 10) and needs_fold(FOLD_ROWS + 1, 10)
    assert not needs_fold(100_000, 200_000) and needs_fold(100_001, 200_000)


def test_what_failed_or_was_undone_is_not_carried() -> None:
    failed, *others = later(None, None, 3, None)
    edits = [replace(failed, status=EditStatus.FAILED, series=None, delta=None, error_code="x"), *others]
    assert [edit.seq for edit in to_carry(edits, ())] == [5]


@pytest.mark.parametrize(
    ("types", "named"),
    [
        ((), None),
        ((DemandType.ORDER,), DemandType.ORDER),
        ((DemandType.ORDER, DemandType.SHIPMENT), None),
    ],
)
def test_a_carried_edit_names_the_only_demand_type_there_was(
    types: tuple[DemandType, ...], named: DemandType | None
) -> None:
    (edit,) = to_carry(later(None), types)
    assert edit.change.demand_type is named


@pytest.mark.parametrize(
    ("operation", "run_first", "periods", "own", "holds"),
    [
        (Operation.SET_TOTAL, JAN, 8, Bucket.WEEK, True),
        (Operation.SET_TOTAL, date(2027, 1, 11), 8, Bucket.WEEK, False),  # the first week is over
        (Operation.DELTA, date(2027, 1, 11), 8, Bucket.WEEK, False),
        (Operation.SCALE, date(2027, 1, 11), 8, Bucket.WEEK, True),
        (Operation.SET_TOTAL, JAN, 4, Bucket.WEEK, False),  # a shorter run: the last week is not in it
        (Operation.SCALE, date(2027, 2, 8), 8, Bucket.WEEK, False),  # all of them are over
        (Operation.SCALE, date(2027, 1, 1), 8, Bucket.MONTH, False),
    ],
)
def test_an_amount_needs_all_of_its_periods(
    operation: Operation, run_first: date, periods: int, own: Bucket, holds: bool
) -> None:
    asked = change(operation=operation)  # five weeks, from JAN to FEB
    if holds:
        check_periods(asked, Bucket.WEEK, run_first, periods, own)
    else:
        with pytest.raises(PeriodsGone):
            check_periods(asked, Bucket.WEEK, run_first, periods, own)
