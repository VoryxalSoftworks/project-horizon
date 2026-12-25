"""The edits of a plan version (issue #431, 05-planning-engine §3 to §5, ADR-0025). Pure.

An edit is an append-only event: a scope, its periods, an operation and the `base_seq` its author saw. All operations
multiply the values of the scope by one factor, so proportions stay, every level still adds up and nothing goes below
zero. Where the scope's values add up to zero, they start again from the statistical forecast.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

from horizon.modules.planning.domain.errors import (
    DemandTypeRequired,
    InvalidAdjustment,
    NothingToSpread,
)
from horizon.modules.planning.domain.grid import OUTSIDE, Bucket, Filter, Hierarchy, step

# Less than this is zero: a value multiplied by 0 and added to again leaves the last bits of a sum behind.
ZERO = 1e-9
LARGEST = 1e15  # above it, a float no longer tells one unit from the next


class Operation(StrEnum):
    SET_TOTAL = "set_total"
    DELTA = "delta"
    SCALE = "scale"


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
    demand_type: str | None  # None: the run's series have one at most

    def __post_init__(self) -> None:
        if not math.isfinite(self.value) or abs(self.value) > LARGEST:
            raise InvalidAdjustment("the value is out of range")
        if self.operation is not Operation.DELTA and self.value < 0:
            raise InvalidAdjustment("a total and a factor are not below zero")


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


@dataclass(frozen=True, slots=True)
class Progress:
    """How far the edits of a version are applied: what a read of its numbers has."""

    seq: int = 0  # every edit up to it has ended
    failed: tuple[int, ...] = ()  # those that changed nothing
    last: int = 0  # the version's newest edit

    @property
    def pending(self) -> bool:
        return self.last > self.seq


@dataclass(frozen=True, slots=True)
class Totals:
    """What a scope has before an edit, in the edit's periods."""

    series: int
    current: float
    statistical: float
    selling: int  # the series whose current values are not all zero
    forecast: int  # those whose statistical values are not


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


class Basis(StrEnum):
    CONSENSUS = "consensus"
    STATISTICAL = "statistical"


@dataclass(frozen=True, slots=True)
class Effect:
    basis: Basis  # the values that the factor multiplies
    factor: float
    before: float
    after: float
    changed: int  # series
    at_zero: int  # series that stay at zero: there is nothing to be proportional to


def effect(change: Change, totals: Totals) -> Effect:
    """What the edit does to these values. Raises NothingToSpread or InvalidAdjustment."""
    from_zero = totals.current <= ZERO
    basis = Basis.STATISTICAL if from_zero else Basis.CONSENSUS
    source = totals.statistical if from_zero else totals.current
    before = 0.0 if from_zero else totals.current
    match change.operation:
        case Operation.SET_TOTAL:
            after = change.value
        case Operation.DELTA:
            after = before + change.value
        case Operation.SCALE:
            after = before * change.value
    if after < 0:
        raise InvalidAdjustment("the edit takes away more than there is")
    if source <= ZERO or (from_zero and after == 0):
        raise NothingToSpread("the series of this scope are at zero in these periods, and so is their forecast")
    changed = totals.forecast if from_zero else totals.selling
    return Effect(basis, after / source, before, after, changed, totals.series - changed)


def check_demand_type(types: frozenset[str], asked: str | None) -> str | None:
    """The type that the numbers of a request are of: a number is of one demand type (#427). None when the run's
    series name none or one, and so nothing has to be told apart. Raises DemandTypeRequired or InvalidAdjustment."""
    named = sorted(types - {""})
    if asked is not None and asked not in named:
        raise InvalidAdjustment("the plan has no series of this demand type")
    if len(types) < 2:
        return None
    if asked is None:
        raise DemandTypeRequired(f"the plan has several demand types, name one: {', '.join(named)}")
    return asked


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
