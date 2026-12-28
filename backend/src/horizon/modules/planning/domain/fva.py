"""Forecast value added (issue #32, 05-planning-engine §6): what the edits of a frozen plan did to its error, once it is
known what was sold. Pure, and without numpy, which the API's image does not have: `fva_errors` has the sums.

Each edit is judged in its place in the log, by how much nearer to the actuals it brought the numbers it found. So what
the adjusters added is, in all, the error of the forecast less that of the plan."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from uuid import UUID

from horizon.core.recurrence import Recurrence
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import Edit, EditStatus, Span, built_on
from horizon.modules.planning.domain.grid import Bucket, Level, step

FREEZE_KIND = "plan-freeze"  # the due row's kind, whose item is the plan version, and the workflow's type
ACCURACY_KIND = "plan-accuracy"
ACCURACY_AT = Recurrence("daily", time(3, 30), "UTC")  # after the freezes of the day
DAY_BEGINS = time(3, 0, tzinfo=UTC)  # midnight in São Paulo; the database has it too (migration 6f2b9d4e8a13)
WINDOW = {Bucket.DAY: 28, Bucket.WEEK: 13, Bucket.MONTH: 3}  # the first periods of a plan, by the run's: those measured
SETTLES = timedelta(weeks=8)  # how long after its window a plan still takes corrections
AGAIN = timedelta(days=6, hours=12)  # a plan is measured once a week at most
LAST_LOOK = timedelta(days=7)  # after a plan has settled, to take what arrived since it was last measured
OLDEST = timedelta(days=170)  # before now: no plan that began earlier is measured (`WINDOW`, `SETTLES`, `LAST_LOOK`)


def begins_at(day: date) -> datetime:
    """When a period that starts on `day` begins."""
    return datetime.combine(day, DAY_BEGINS)


def counted(
    first: date, periods: int, own: Bucket, *, published: datetime, until: datetime, last: date | None
) -> Span | None:
    """The periods of a plan that count: of its window, those that the plan was published before, that had ended at
    `until`, when the actuals were taken, and that are not after `last`, the newest period these have. None: not one."""
    if last is None:
        return None
    starts = [step(first, place, own) for place in range(min(periods, WINDOW[own]))]
    places = [
        place
        for place, start in enumerate(starts)
        if published <= begins_at(start) and begins_at(step(start, 1, own)) <= until and start <= last
    ]
    return Span(places[0], len(places)) if places else None


def settles_at(first: date, periods: int, own: Bucket) -> datetime:
    """From when on corrections of what was sold change nothing any more."""
    return begins_at(step(first, min(periods, WINDOW[own]), own)) + SETTLES


def is_due(settles: datetime, measured: datetime | None, now: datetime) -> bool:
    """Whether to look for newer actuals of a plan, which was last measured at `measured`. Once it has settled there is
    one last look, or a correction that came since would be lost."""
    if now < settles:
        return measured is None or now - measured >= AGAIN
    return now < settles + LAST_LOOK and (measured is None or measured < settles)


def is_final(settles: datetime, measured: datetime, now: datetime) -> bool:
    return measured >= settles or now >= settles + LAST_LOOK


class Awaits(StrEnum):
    """What a plan without a result waits for, or why it gets none."""

    FREEZE = "freeze"  # only a frozen plan is compared
    PERIOD = "period"  # the first period that counts is not over
    DEMAND = "demand"  # that of a period that is over, or the day's comparison
    PUBLISHED_LATE = "published_late"  # after the last period that could count began: never compared
    DEMAND_LATE = "demand_late"  # none came while the plan took any: never compared
    LEVEL = "level"  # the plan was compared, and not at the level asked for


def awaited(
    first: date, periods: int, own: Bucket, *, published: datetime, now: datetime
) -> tuple[Awaits, date | None]:
    """Why a frozen plan was not compared yet, and for a period that is not over, the day after its last."""
    starts = [step(first, place, own) for place in range(min(periods, WINDOW[own]))]
    begun_after = next((start for start in starts if published <= begins_at(start)), None)
    if begun_after is None:
        return Awaits.PUBLISHED_LATE, None
    over = step(begun_after, 1, own)
    if now < begins_at(over):
        return Awaits.PERIOD, over
    if now >= settles_at(first, periods, own) + LAST_LOOK:
        return Awaits.DEMAND_LATE, None
    return Awaits.DEMAND, None


@dataclass(frozen=True, slots=True)
class Turn:
    """Edits of one adjuster with none of another between them. What they add to the accuracy is the same whether they
    are looked at one by one or together."""

    adjuster: int  # the place in the list of adjusters
    seqs: tuple[int, ...]


def turns_of(edits: Sequence[Edit]) -> tuple[tuple[str, ...], tuple[Turn, ...]]:
    """The adjusters of a plan, and their turns in order, from all of its edits. One that failed, a lock, and an edit
    that was undone, with its undo, are of nobody."""
    applied = [edit for edit in edits if edit.status is EditStatus.APPLIED and edit.change.moves]
    adjusters: dict[str, int] = {}
    turns: list[Turn] = []
    for edit in built_on(applied):
        who = adjusters.setdefault(edit.created_by, len(adjusters))
        if turns and turns[-1].adjuster == who:
            turns[-1] = Turn(who, (*turns[-1].seqs, edit.seq))
        else:
            turns.append(Turn(who, (edit.seq,)))
    return tuple(adjusters), tuple(turns)


@dataclass(frozen=True, slots=True)
class Counted:
    """Series and periods, by period: those compared, and those left out."""

    compared: tuple[int, ...]
    missing: tuple[int, ...]  # without a record
    censored: tuple[int, ...]  # sold less than was wanted, for want of stock

    @property
    def series(self) -> int:
        """All of them: each is in one of the three in every period."""
        return self.compared[0] + self.missing[0] + self.censored[0]


@dataclass(frozen=True, slots=True)
class Share:
    units: float
    percent: float | None  # of what was sold; None when that is not above zero


@dataclass(frozen=True, slots=True)
class LevelResult:
    """The errors at one level, by period, in units: the sum of |value - sold| over its nodes."""

    sold: tuple[float, ...]
    forecast_error: tuple[float, ...]
    plan_error: tuple[float, ...]
    gained: tuple[tuple[float, ...], ...]  # by adjuster: how much less error their edits left
    counted: Counted

    def by_period(self, values: Sequence[float]) -> list[Share]:
        return [_share(value, sold) for value, sold in zip(values, self.sold, strict=True)]

    def total(self, values: Sequence[float]) -> Share:
        return _share(sum(values), sum(self.sold))


def _share(value: float, sold: float) -> Share:
    return Share(value, 100 * value / sold if sold > 0 else None)


@dataclass(frozen=True, slots=True)
class Key:
    """Which numbers a result is of."""

    demand_type: DemandType | None
    level: Level | None  # None: each series on its own


@dataclass(frozen=True, slots=True)
class Measured:
    """What a plan was compared with, and when."""

    plan_version_id: UUID
    snapshot_version: int  # of the demand history of the run's grain
    first_period: date
    periods: int
    measured_at: datetime
