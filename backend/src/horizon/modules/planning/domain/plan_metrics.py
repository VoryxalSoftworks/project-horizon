"""A question about a plan's numbers by any of its dimensions (issue #563, 07-ai-copilot §2.2): what the grid answers
level by level, grouped as a metric query asks. Pure."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.errors import InvalidGridQuery
from horizon.modules.planning.domain.grid import Bucket, Filter, Level


class Measure(StrEnum):
    """The two numbers of a row of the grid."""

    STATISTICAL = "statistical"  # the forecast of the run that the plan is built on
    CONSENSUS = "consensus"  # the same with the plan's edits


class Key(StrEnum):
    """What rows may be told apart by, besides the levels of the hierarchies."""

    DEMAND_TYPE = "demand_type"
    PERIOD = "period"


@dataclass(frozen=True, slots=True)
class Question:
    measures: tuple[Measure, ...]
    by: tuple[Level | Key, ...]  # a row for each of their combinations
    filters: tuple[Filter, ...]
    demand_types: tuple[str, ...] | None  # any of them; None: whichever the series have
    bucket: Bucket | None  # None: the forecast's own periods
    first: date | None
    last: date | None
    order_by: int | None  # a place in `measures`, the largest first; None: by the codes
    limit: int
    max_rows_read: int  # over it the store refuses, before it reads

    @property
    def levels(self) -> tuple[Level, ...]:
        return (*(one for one in self.by if isinstance(one, Level)), *(one.at for one in self.filters))

    def check_types(self, types: Collection[DemandType]) -> None:
        """Whether a run with these demand types can answer: two types are never added."""
        if not types and (Key.DEMAND_TYPE in self.by or self.demand_types is not None):
            raise InvalidGridQuery("the plan's series have no demand_type")
        one = self.demand_types is not None and len(set(self.demand_types)) == 1
        if len(types) > 1 and Key.DEMAND_TYPE not in self.by and not one:
            raise InvalidGridQuery("the series have demand types, which never add up: group by them or filter by one")


@dataclass(frozen=True, slots=True)
class AnswerRow:
    codes: tuple[str | None, ...]  # by `Question.by`; a period is its first day; None: the series under no node
    values: tuple[float, ...]  # by `Question.measures`
