"""Which locks cover a series, and what an edit does around them, without a database (issue #506)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import UUID

import pytest

from horizon.modules.planning.domain import locks as lock_rules
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import (
    Basis,
    Change,
    Edit,
    EditStatus,
    Operation,
    Rule,
    Totals,
    built_on,
    check_periods,
    effect,
    parts_among,
    to_carry,
)
from horizon.modules.planning.domain.errors import (
    InvalidAdjustment,
    LocksExceedTotal,
    NothingToSpread,
    PeriodsGone,
    ScopeLocked,
    TooManyLocks,
)
from horizon.modules.planning.domain.grid import Bucket, Filter, Hierarchy, Level
from horizon.modules.planning.domain.locks import MAX_LOCKS, Locks, check_room, named

JAN, FEB, MAR = date(2027, 1, 4), date(2027, 2, 1), date(2027, 3, 1)
ITEM, BRAND = Level(Hierarchy.PRODUCT, 1), Level(Hierarchy.PRODUCT, 2)
PLACE = Level(Hierarchy.LOCATION, 1)


def lock(*scope: Filter, first: date = JAN, last: date = MAR, kind: DemandType | None = None) -> Change:
    return Change(Operation.LOCK, 0.0, scope, first, last, kind)


def test_a_code_passes_the_locks_that_name_it_or_no_code_of_its_level() -> None:
    found = Locks.of(
        [
            lock(Filter(ITEM, ("A", "B"))),
            lock(Filter(ITEM, ("B",)), Filter(PLACE, ("L",)), last=JAN),
            lock(Filter(BRAND, ("X",)), first=FEB),
            lock(Filter(ITEM, ("A", "B")), Filter(ITEM, ("B", "C")), kind=DemandType.ORDER),
            lock(Filter(BRAND, ("",))),
        ]
    )
    items = found.levels[ITEM]
    assert [items.of(code) for code in ("A", "B", "C", "Z")] == [0b10101, 0b11111, 0b10100, 0b10100]
    assert [found.levels[PLACE].of(code) for code in ("L", "M")] == [0b11111, 0b11101]
    assert [found.levels[BRAND].of(code) for code in ("X", "Y")] == [0b01111, 0b01011]
    assert found.demand_types is not None
    assert [found.demand_types.of(code) for code in ("order", "pos")] == [0b11111, 0b10111]
    # A member that the hierarchy does not have is under none of its nodes.
    assert found.outside(Hierarchy.PRODUCT) == 0b11011 and found.outside(Hierarchy.LOCATION) == 0b11111
    assert [found.at(start) for start in (JAN, FEB, date(2027, 4, 5))] == [0b11011, 0b11101, 0]


def test_a_version_has_room_for_so_many_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    many = [lock(Filter(ITEM, (f"I{place}",))) for place in range(MAX_LOCKS)]
    check_room(many)
    assert max(Locks.of(many).levels[ITEM].bits) < 2**256
    with pytest.raises(TooManyLocks):
        check_room([*many, lock()])
    wide = [lock(Filter(ITEM, tuple(f"{place}-{code}-{'x' * 40}" for code in range(200)))) for place in range(11)]
    check_room(wide[:9])
    with pytest.raises(TooManyLocks):
        check_room(wide)
    monkeypatch.setattr(lock_rules, "MAX_CHARACTERS", 3000)
    with pytest.raises(TooManyLocks):  # few codes, whose bits are long
        check_room(many)


# Three products with 50, 30 and 20, the first one locked. The other two sold 100 and 300.
FREE = Totals(2, 50.0, 50.0, 2, 2, locked=50.0, locked_statistical=50.0, locked_whole=1)
SOLD = Totals(2, 50.0, 50.0, 2, 2, 400.0, 2, 2, 50.0, 50.0, 1, 0, (400.0,))
ALIKE = Totals(2, 50.0, 50.0, 2, 2, 0.0, 2, 2, 50.0, 50.0, 1, 0, (2.0,))


def change(operation: Operation, value: float, rule: Rule = Rule.PROPORTIONAL) -> Change:
    return Change(operation, value, (), JAN, JAN, None, rule, 13 if rule is Rule.REFERENCE else None)


@pytest.mark.parametrize(
    ("operation", "value", "rule", "totals", "wanted"),
    [
        (Operation.SET_TOTAL, 120, Rule.PROPORTIONAL, FREE, (42, 28)),
        (Operation.DELTA, 20, Rule.PROPORTIONAL, FREE, (42, 28)),
        (Operation.SCALE, 1.2, Rule.PROPORTIONAL, FREE, (42, 28)),
        (Operation.SET_TOTAL, 120, Rule.EQUAL, ALIKE, (35, 35)),
        (Operation.DELTA, 20, Rule.EQUAL, ALIKE, (40, 30)),
        (Operation.SET_TOTAL, 120, Rule.REFERENCE, SOLD, (17.5, 52.5)),
        (Operation.DELTA, 20, Rule.REFERENCE, SOLD, (35, 35)),
    ],
)
def test_what_is_free_carries_the_change(
    operation: Operation, value: float, rule: Rule, totals: Totals, wanted: tuple[float, float]
) -> None:
    asked = change(operation, value, rule)
    found = effect(asked, totals, [50.0])
    assert found.before == 100 and found.after == pytest.approx(120) and found.changed == 2
    (share,) = found.shares
    if found.basis is Basis.CONSENSUS:
        values = [30 * share, 20 * share]
    else:
        weights = (1, 1) if found.basis is Basis.EQUAL else (100, 300)
        kept = (0, 0) if asked.replaces else (30, 20)
        values = [one + weight * share for one, weight in zip(kept, weights, strict=True)]
    assert values == pytest.approx(wanted)


def test_what_locks_leave_no_room_for_is_refused() -> None:
    for asked in (change(Operation.SET_TOTAL, 49), change(Operation.DELTA, -51), change(Operation.SCALE, 0.4)):
        with pytest.raises(LocksExceedTotal) as refused:
            effect(asked, FREE)
        assert refused.value.locked == 50
    with pytest.raises(InvalidAdjustment):
        effect(change(Operation.DELTA, -101), FREE)
    found = effect(change(Operation.SET_TOTAL, 50.000004), FREE)  # what they have, as a person reads it
    assert (found.after, found.shares, found.to_zero) == (50, (0,), 2)
    with pytest.raises(ScopeLocked):
        effect(change(Operation.SCALE, 1), Totals(0, 0, 0, 0, 0, locked=50, locked_whole=3))
    empty = Totals(2, 0, 0, 0, 0, locked=50, locked_whole=1)
    for asked in (change(Operation.SCALE, 2), change(Operation.SET_TOTAL, 50)):
        with pytest.raises(NothingToSpread):
            effect(asked, empty)


def test_a_period_where_nobody_takes_part_leaves_it_to_the_others() -> None:
    assert parts_among([10, 30, 60], [2, 0, 1]) == pytest.approx([1 / 7, 0, 6 / 7])
    assert parts_among([0, 5, 0], [2, 0, 1]) == [0.5, 0, 0.5]
    assert parts_among([1, 1], [0, 0]) == [0, 0]
    whole = Totals.of(
        [
            Totals(1, 1, 1, 1, 1, takers=(1.0, 0.0)),
            Totals(1, 1, 1, 1, 1),
            Totals(1, 1, 1, 1, 1, locked=5, takers=(0.5, 2.0)),
        ]
    )
    assert (whole.takers, whole.locked) == ((1.5, 2.0), 5)


def event(seq: int, operation: Operation, undoes: int | None = None, status: str = "applied") -> Edit:
    asked = Change(operation, 0.0, (), JAN, FEB, None)
    now = datetime(2027, 1, 1, tzinfo=UTC)
    series, delta, error = (0, 0.0, None) if status == "applied" else (None, None, "periods_gone")
    ended = (EditStatus(status), series, delta, error, now)
    return Edit(UUID(int=seq), UUID(int=0), seq, seq - 1, asked, "x", "u", now, *ended, undoes)


LOCK, UNLOCK, SCALE, UNDO = Operation.LOCK, Operation.UNLOCK, Operation.SCALE, Operation.UNDO


def test_a_lock_in_force_stands_on_an_edit() -> None:
    assert [one.seq for one in built_on([event(2, LOCK)])] == [2]
    assert built_on([event(2, LOCK), event(3, UNLOCK, 2)]) == []
    assert built_on([event(5, UNLOCK, 1)]) == []  # of a lock that the edit was made around


@pytest.mark.parametrize(
    ("log", "kept"),
    [
        ([event(1, LOCK), event(2, SCALE), event(3, UNLOCK, 1), event(4, SCALE)], [1, 2, 3, 4]),
        ([event(1, LOCK), event(2, UNLOCK, 1), event(3, SCALE), event(4, LOCK)], [3, 4]),
        ([event(1, LOCK), event(2, SCALE), event(3, UNDO, 2), event(4, UNLOCK, 1)], []),
        ([event(1, LOCK, status="failed"), event(2, SCALE), event(3, UNLOCK, 1)], [2]),
    ],
)
def test_a_new_version_keeps_the_locks_that_its_edits_were_made_around(log: list[Edit], kept: list[int]) -> None:
    assert [one.seq for one in to_carry(log, [DemandType.ORDER])] == kept
    assert all(one.change.demand_type is DemandType.ORDER for one in to_carry(log, [DemandType.ORDER]))


def test_a_lock_holds_the_periods_that_are_left() -> None:
    check_periods(lock(first=JAN, last=FEB), Bucket.WEEK, FEB, 4, Bucket.WEEK)
    check_periods(Change(UNLOCK, 0.0, (), JAN, JAN, None), Bucket.WEEK, MAR, 4, Bucket.WEEK)
    for own, start in ((Bucket.WEEK, MAR), (Bucket.MONTH, JAN)):
        with pytest.raises(PeriodsGone):
            check_periods(lock(first=JAN, last=FEB), Bucket.WEEK, start, 4, own)


def test_the_bits_name_the_locks() -> None:
    assert named(["a", "b", "c"], 0b101) == ["a", "c"]
    assert named(["a", "b", "c"], 0) == []
    assert named(range(200), 1 << 199) == [199]
