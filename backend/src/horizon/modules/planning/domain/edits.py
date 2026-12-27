"""The edits of a plan version (issue #431, 05-planning-engine §3 to §5, ADR-0025). Pure.

An edit is an append-only event: a scope, its periods, an operation and the `base_seq` its author saw. Its rule says how
its amount is shared between the series of the scope (issue #107, `effect`). Every level still adds up, and nothing goes
below zero.

An undo is an edit too (issue #31): it takes away what an earlier one added, and only while nothing is built on that.

A lock and its unlock are events of the same log (issue #506): they change no number, and an edit leaves the cells that
are locked when its turn comes as they are (`horizon.modules.planning.domain.locks`).

A version made from an earlier one has that one's edits (issue #433): `to_carry` says which, and `check_periods` whether
the new run has the periods of one.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.errors import (
    InvalidAdjustment,
    LocksExceedTotal,
    NothingToSpread,
    PeriodsGone,
    ScopeLocked,
)
from horizon.modules.planning.domain.grid import OUTSIDE, Bucket, Filter, Hierarchy, step

# Less than this is zero: a value multiplied by 0 and added to again leaves the last bits of a sum behind.
ZERO = 1e-9
NOISE = 1e-15  # and so is less than this share of the largest edit: what is left of it once it is undone
MAX_SERIES = 2_000_000  # that one edit changes: the design limit of a tenant (00-overview §8)
ROUNDING = 1e-13  # of a series's own amounts: a sum of them that is less is what rounding left, over up to 156 periods
READ = 1e-5  # a person who types what the locked cells have reads it with six decimals
FOLD_ROWS = 10_000  # fewer cost a read nothing
LARGEST = 1e15  # above it, a float no longer tells one unit from the next
YEAR = {Bucket.DAY: 365, Bucket.WEEK: 52, Bucket.MONTH: 12}  # periods of history that a rule may look at, by the run's


class Operation(StrEnum):
    SET_TOTAL = "set_total"
    DELTA = "delta"
    SCALE = "scale"
    UNDO = "undo"  # of an earlier edit, with its scope; the value is what it adds in all
    LOCK = "lock"  # no later edit changes the cells of its scope
    UNLOCK = "unlock"  # of an earlier lock, with its scope


class Rule(StrEnum):
    """How an edit is shared between the series of its scope."""

    PROPORTIONAL = "proportional"  # by what each has
    EQUAL = "equal"
    REFERENCE = "reference"  # by what each sold in the last periods before the plan


class Basis(StrEnum):
    """What an edit was shared by."""

    CONSENSUS = "consensus"
    STATISTICAL = "statistical"
    HISTORY = "history"
    EQUAL = "equal"


class EditStatus(StrEnum):
    PENDING = "pending"
    APPLIED = "applied"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Change:
    """What an edit asks for."""

    operation: Operation
    value: float
    scope: tuple[Filter, ...]  # a series passes all of them; none: the whole plan
    first: date  # the start of its first period, and of its last
    last: date
    demand_type: DemandType | None  # None: the run's series have one at most
    rule: Rule | None = None  # None: an undo, or an edit from before there were rules, which is applied as it was then
    reference_periods: int | None = None  # of the rule `reference`

    @property
    def replaces(self) -> bool:
        """Whether the values of the scope give way to new ones. If not, the edit adds to them."""
        return self.operation is Operation.SET_TOTAL

    @property
    def moves(self) -> bool:
        """Whether it can change a number. A lock and an unlock never do."""
        return self.operation not in (Operation.LOCK, Operation.UNLOCK)

    def __post_init__(self) -> None:
        largest = math.inf if self.operation is Operation.UNDO else LARGEST  # an edit may have added more than it asked
        if not math.isfinite(self.value) or abs(self.value) > largest:
            raise InvalidAdjustment("the value is out of range")
        if self.operation in (Operation.SET_TOTAL, Operation.SCALE) and self.value < 0:
            raise InvalidAdjustment("a total and a factor are not below zero")
        if self.rule in (Rule.EQUAL, Rule.REFERENCE):
            if self.operation is Operation.SCALE:
                raise InvalidAdjustment("a factor multiplies what each series has: its rule is proportional")
            if self.value < 0:
                raise InvalidAdjustment("only the proportional rule takes away: another would leave less than zero")
        if (self.rule is Rule.REFERENCE) != (self.reference_periods is not None):
            raise InvalidAdjustment("the rule reference, and no other, has reference_periods")


@dataclass(frozen=True, slots=True)
class Edit:
    id: UUID
    plan_version_id: UUID
    seq: int
    base_seq: int
    change: Change
    reason: str
    created_by: str
    created_at: datetime
    status: EditStatus
    series: int | None  # how many it changed, once applied
    delta: float | None  # what it added in all
    error_code: str | None
    ended_at: datetime | None
    undoes: int | None = None  # the `seq` of the edit that an undo takes back, or of the lock that an unlock does
    carried_from: int | None = None  # its `seq` in the version that this one was made from
    basis: Basis | None = None  # what it was shared by, and the shares, once applied: only of one with a rule
    shares: tuple[float, ...] | None = None


@dataclass(frozen=True, slots=True)
class Progress:
    """How far the edits of a version are applied: what a read of its numbers has."""

    seq: int = 0  # every edit up to it has ended
    failed: tuple[int, ...] = ()  # those that changed nothing
    last: int = 0  # the version's newest edit
    folded: int = 0  # the edits up to it are also added up, one row per series; 0: none are
    largest: float = 0.0  # what one of them added or took away at most, in all

    @property
    def pending(self) -> bool:
        return self.last > self.seq

    @property
    def zero(self) -> float:
        """A series that adds up to no more is at zero: the sums of floats leave as much behind."""
        return max(ZERO, NOISE * self.largest)


@dataclass(frozen=True, slots=True)
class Totals:
    """What a scope has before an edit, in the edit's periods. With locks, it is what the cells have that are not
    locked, and `series` are those with such a cell; `locked` and what follows it are about the others."""

    series: int
    current: float
    statistical: float
    selling: int  # the series whose current values are not all zero
    forecast: int  # those whose statistical values are not
    sold: float = 0.0  # in the periods of the history that were looked at; 0 when nobody looked
    sellers: int = 0  # the series that sold something there
    both: int = 0  # those that also have current values
    locked: float = 0.0  # the current values of the locked cells
    locked_statistical: float = 0.0
    locked_whole: int = 0  # series with every period of the edit locked
    locked_partly: int = 0  # and with some
    # Only around locks, and only for what is shared by weight: the weights that take part in each period, added up.
    # `sellers` are then the series that get something, whatever the weight is.
    takers: tuple[float, ...] = ()

    @classmethod
    def of(cls, parts: Sequence[Totals]) -> Totals:
        """Those of a scope, from those of its parts."""
        return cls(
            sum(one.series for one in parts),
            math.fsum(one.current for one in parts),
            math.fsum(one.statistical for one in parts),
            sum(one.selling for one in parts),
            sum(one.forecast for one in parts),
            math.fsum(one.sold for one in parts),
            sum(one.sellers for one in parts),
            sum(one.both for one in parts),
            math.fsum(one.locked for one in parts),
            math.fsum(one.locked_statistical for one in parts),
            sum(one.locked_whole for one in parts),
            sum(one.locked_partly for one in parts),
            tuple(math.fsum(period) for period in zip(*(one.takers for one in parts if one.takers), strict=True)),
        )

    def changed_by(self, change: Change, basis: Basis, shares: Sequence[float]) -> int:
        """How many of these series an edit with these shares changes."""
        if basis is Basis.CONSENSUS:
            return self.selling
        if basis is Basis.STATISTICAL:
            return self.forecast
        sellers, both = self.taking(basis)
        if not any(shares):
            sellers = both = 0
        return sellers + (self.selling - both if change.replaces else 0)

    def taking(self, basis: Basis) -> tuple[int, int]:
        """The series that get a part of what is shared by weight, and those of them with current values."""
        everyone = basis is Basis.EQUAL and not self.takers
        return (self.series, self.selling) if everyone else (self.sellers, self.both)

    @property
    def at_zero(self) -> bool:
        """The plan and its forecast both are: the proportional rule needs the history."""
        return self.current <= ZERO and self.statistical <= ZERO


@dataclass(frozen=True, slots=True)
class Span:
    """The periods of an edit, by their places in the run."""

    skipped: int
    length: int


def span(first: date | None, last: date | None, run_first: date, periods: int, own: Bucket) -> Span:
    """The run's periods that start from `first` to `last`. Raises InvalidAdjustment when there are none."""
    starts = [step(run_first, place, own) for place in range(periods)]
    places = [
        place
        for place, start in enumerate(starts)
        if (first is None or start >= first) and (last is None or start <= last)
    ]
    if not places:
        raise InvalidAdjustment("no period of the plan starts in these days")
    return Span(places[0], len(places))


@dataclass(frozen=True, slots=True)
class Effect:
    """What an edit does. `shares` has one number for a basis of values, `consensus` or `statistical`: the factor that
    multiplies them. For the others it has one per period: what a series gets there for each unit of its weight, which
    is what it sold, or 1."""

    basis: Basis
    shares: tuple[float, ...]
    before: float
    after: float
    changed: int  # series
    at_zero: int  # series that stay at zero
    from_zero: int = 0  # series at zero that get something
    to_zero: int = 0  # series that are left with nothing

    @classmethod
    def recorded(cls, change: Change, basis: Basis, shares: tuple[float, ...], series: int, delta: float) -> Effect:
        """That of an applied edit, from the log."""
        if basis is Basis.CONSENSUS:  # the shares are one factor, of what there was
            before = 0.0 if shares[0] == 1 else delta / (shares[0] - 1)
        else:
            before = change.value - delta if change.replaces else 0.0
        return cls(basis, shares, before, before + delta, series, 0)

    @property
    def factor(self) -> float:
        return self.shares[0]


def effect(change: Change, totals: Totals, shape: Sequence[float] = ()) -> Effect:
    """What the edit does to these values. `shape` is what the scope has in each period of the edit, of the plan or,
    where that is zero, of the forecast: the shares by history, and the equal ones, are between series and keep it.
    Raises NothingToSpread or InvalidAdjustment.

    - `proportional`: by the plan's values; where they add up to zero, by the forecast's; then by the history of the
      last year; then equally. An edit from before there were rules stops at the forecast, and so does a factor.
    - `equal`: every series of the scope has the same weight.
    - `reference`: the weight of a series is what it sold. Where none sold there is nothing to go by.

    The total is always that of the whole scope, locked cells included: what is not locked carries all of the change,
    and is what the weights and the shape are of. Raises ScopeLocked when there is no such cell, and LocksExceedTotal
    when the locked ones have more than the total asked."""
    if totals.locked_whole and not totals.series:
        raise ScopeLocked("every cell of this scope is locked in these periods")
    from_zero = totals.current <= ZERO
    locked = totals.locked if totals.locked > ZERO else 0.0
    before = (0.0 if from_zero else totals.current) + locked
    match change.operation:
        case Operation.SET_TOTAL:
            after = change.value
        case Operation.DELTA:
            after = before + change.value
        case Operation.SCALE:
            after = before * change.value
        case Operation.UNDO:
            raise InvalidAdjustment("an undo takes back what an edit added: it is not spread")
    free = after - locked  # what the cells that are not locked add up to
    # All of it is taken away, but for what rounding left of the sum, or of the locked cells as a person reads them.
    if abs(free) <= max(ROUNDING * before, READ if locked else 0.0):
        free, after = 0.0, locked
    if after < 0:
        raise InvalidAdjustment("the edit takes away more than there is")
    if free < 0:
        raise LocksExceedTotal("the locked cells of this scope have more than the total asked", locked=locked)
    basis = _basis(change, totals)
    if basis is None or (from_zero and free == 0):
        raise NothingToSpread("the series of this scope are at zero in these periods, and so is what they go by")
    if basis is Basis.CONSENSUS:
        shares: tuple[float, ...] = (free / totals.current,)
    elif basis is Basis.STATISTICAL:
        shares = (free / totals.statistical,)
    else:
        amount = free if change.replaces else change.value
        if totals.takers:
            parts = parts_among(shape, totals.takers)
            shares = tuple(
                amount * part / weight if part else 0.0 for part, weight in zip(parts, totals.takers, strict=True)
            )
        else:
            weight = float(totals.series) if basis is Basis.EQUAL else totals.sold
            shares = tuple(amount * part / weight for part in _parts(shape))
    changed = totals.changed_by(change, basis, shares)
    if changed > MAX_SERIES:
        raise InvalidAdjustment(f"an edit changes at most {MAX_SERIES} series: name a smaller scope")
    gaining = losing = 0
    sellers, both = totals.taking(basis)
    if any(shares):
        gaining = {
            Basis.CONSENSUS: 0,
            Basis.STATISTICAL: totals.forecast,
            Basis.HISTORY: sellers - both,
            Basis.EQUAL: sellers - both,
        }[basis]
    if free == 0:
        losing = totals.selling
    elif basis in (Basis.HISTORY, Basis.EQUAL) and change.replaces:
        losing = totals.selling - both
    left = totals.series - totals.selling - gaining
    return Effect(basis, shares, before, after, changed, left, gaining, losing)


def _basis(change: Change, totals: Totals) -> Basis | None:
    """What the edit is shared by; None when there is nothing."""
    if totals.series == 0:
        return None
    if change.rule is Rule.EQUAL:
        return Basis.EQUAL
    if change.rule is Rule.REFERENCE:
        return Basis.HISTORY if totals.sold > ZERO else None
    if totals.current > ZERO:
        return Basis.CONSENSUS
    if totals.statistical > ZERO:
        return Basis.STATISTICAL
    if change.rule is None or change.operation is Operation.SCALE:
        return None
    return Basis.HISTORY if totals.sold > ZERO else Basis.EQUAL


def _parts(shape: Sequence[float]) -> list[float]:
    """The part of each period; the same for all when the scope has nothing in any."""
    values = [max(one, 0.0) for one in shape]
    total = math.fsum(values)
    return [one / total for one in values] if total > ZERO else [1 / len(values)] * len(values)


def parts_among(shape: Sequence[float], takers: Sequence[float]) -> list[float]:
    """The part of each period where only some have cells that are not locked. One in which nobody takes part has
    none, and leaves it to the others."""
    open_ = [place for place, weight in enumerate(takers) if weight > 0]
    found = [0.0] * len(takers)
    if open_:
        for place, part in zip(open_, _parts([shape[place] for place in open_]), strict=True):
            found[place] = part
    return found


def tolerance(before: float, after: float) -> float:
    """How far the rows of an edit may add up from what it adds: hundredths of a unit, or the last digits of totals so
    large that a sum of floats has no more. Rows further off are not those of the edit."""
    return max(0.01, 1e-12 * max(before, after))


# ---- which edits meet ---------------------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Lines:
    """The nodes above the codes that some edits name, in one hierarchy version: level to code, by code."""

    members: Mapping[str, Mapping[int, str]]
    nodes: Mapping[str, Mapping[int, str]]

    def at(self, one: Filter, code: str, level: int) -> str:
        """The code at `level`, at or above that of the filter; OUTSIDE when there is none."""
        if level == one.at.level:
            return code
        line = self.members if one.at.level == 1 else self.nodes
        return line.get(code, {}).get(level, OUTSIDE)


def overlap(one: Change, other: Change, lines: Mapping[Hierarchy, Lines]) -> bool:
    """Whether two edits may have changed the same number, judged by their scopes: their periods meet and, in each
    hierarchy, one's nodes hold or are under the other's. Two scopes may meet where no series is; two that change one
    number always do."""
    if one.last < other.first or other.last < one.first:
        return False
    if one.demand_type != other.demand_type and None not in (one.demand_type, other.demand_type):
        return False
    return all(
        _meet(mine, theirs, lines[mine.at.hierarchy])
        for mine in one.scope
        for theirs in other.scope
        if mine.at.hierarchy is theirs.at.hierarchy
    )


def _meet(one: Filter, other: Filter, lines: Lines) -> bool:
    lower, upper = sorted((one, other), key=lambda each: each.at.level)
    return any(lines.at(lower, code, upper.at.level) in upper.codes for code in lower.codes)


def needs_fold(rows: int, series: int) -> bool:
    """Whether the edits since the last fold have so many rows, one per edit and series, that reads feel them: more
    than half of the run's `series`. A read then sums at most two and a half rows per series, however many edits there
    are, and the folds of a plan have at most twice the rows of its edits."""
    return rows > max(FOLD_ROWS, series // 2)


def built_on(later: Sequence[Edit]) -> list[Edit]:
    """Of the edits after one that changed the same numbers, in order, those that stand on it. An edit and its undo,
    both later, leave what was there before them; an undo of something earlier changes it as any edit does. So do a
    lock and its unlock, while a lock that is left stands on the edit: its cells would change. An unlock of something
    earlier changes no number."""
    left = {edit.seq: edit for edit in later}
    for edit in reversed(later):
        if edit.seq in left and edit.undoes in left:
            del left[edit.seq], left[edit.undoes]
    return [edit for edit in left.values() if edit.change.operation is not Operation.UNLOCK]


# ---- edits of an earlier version ------------------------------------------------------------------------------ #


def to_carry(edits: Sequence[Edit], types: Sequence[DemandType]) -> list[Edit]:
    """Of all the edits of a version, in order, those that its numbers have: not one that failed, nor an edit and its
    undo. The locks and unlocks stay in their places between them, or an edit would fall on cells that were locked when
    it was made. A lock that was removed before the next edit that is kept is left out.

    `types` are the demand types of its run: an edit made where there was only one names it from here on, so it is never
    spread over others that a newer run has."""
    applied = [edit for edit in edits if edit.status is EditStatus.APPLIED]
    moved = built_on([edit for edit in applied if edit.change.moves])
    locks = {edit.seq: edit for edit in applied if edit.change.operation is Operation.LOCK}
    unlocks = [edit for edit in applied if edit.change.operation is Operation.UNLOCK and edit.undoes in locks]
    for unlock in unlocks:
        if unlock.undoes is not None and not any(unlock.undoes < edit.seq < unlock.seq for edit in moved):
            del locks[unlock.undoes]
    marks = [*locks.values(), *(unlock for unlock in unlocks if unlock.undoes in locks)]
    kept = sorted([*moved, *marks], key=lambda edit: edit.seq)
    if len(types) != 1:
        return kept
    return [
        replace(edit, change=replace(edit.change, demand_type=edit.change.demand_type or types[0])) for edit in kept
    ]


def check_periods(change: Change, made_in: Bucket, run_first: date, periods: int, own: Bucket) -> None:
    """Whether an edit of a version whose run has `made_in` buckets can be applied to a run of `periods` buckets of
    `own` from `run_first`. A factor, or a lock, holds for those of its periods that are left; an amount needs them all.
    An unlock needs none. Raises
    PeriodsGone."""
    if change.operation is Operation.UNLOCK:
        return
    starts = [step(run_first, place, own) for place in range(periods)]
    if own is made_in:
        if change.first in starts and change.last in starts:
            return
        if change.operation in (Operation.SCALE, Operation.LOCK) and any(
            change.first <= start <= change.last for start in starts
        ):
            return
    raise PeriodsGone("the plan's run does not have the periods of this edit")
