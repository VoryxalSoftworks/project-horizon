"""Comments on a plan (issue #108, 05-planning-engine §5.7). Pure.

A comment is on cells, or on an event of the log of edits, or it replies to one. It belongs to its plan version, whose
hierarchies never change, so what it is on never moves. Its text never holds a person: `@[1]` is the place of its first
mention, and whom it names is kept beside it, where it can be deleted.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import Lines
from horizon.modules.planning.domain.errors import InvalidComment
from horizon.modules.planning.domain.grid import OUTSIDE, Filter, Hierarchy, Level

MAX_LENGTH = 2_000  # characters, places of mentions included
MAX_MENTIONS = 10
MAX_REPLIES = 200  # to one comment, those that were deleted included
MAX_COMMENTS = 10_000  # of a plan version, replies and those that were deleted included
_PLACE = re.compile(r"@\[(\d{1,4})\]")


@dataclass(frozen=True, slots=True)
class Cell:
    """The cells that a comment is on: some series, in some periods."""

    scope: tuple[Filter, ...]
    first: date  # the start of its first period, and of its last
    last: date
    demand_type: DemandType | None  # None: the plan has one at most

    @property
    def key(self) -> str:
        return key_of(self.scope, self.demand_type)


@dataclass(frozen=True, slots=True)
class Comment:
    id: UUID
    plan_version_id: UUID
    root_id: UUID | None  # the comment that it replies to
    adjustment_id: UUID | None
    cell: Cell | None
    body: str | None  # None: it was deleted
    created_by: str
    created_at: datetime
    deleted_at: datetime | None
    replies: int = 0  # those that were not deleted
    mentions: Mapping[int, str] | None = None  # the user at each place; one who was deleted is at none


def check_text(text: str, mentions: Sequence[str]) -> str:
    """The text, ready to be kept. Raises InvalidComment unless each mention has its place in it, and no place is of
    nobody."""
    text = text.strip()
    if not 1 <= len(text) <= MAX_LENGTH:
        raise InvalidComment(f"a comment has 1 to {MAX_LENGTH} characters")
    if len(mentions) > MAX_MENTIONS or len(set(mentions)) != len(mentions):
        raise InvalidComment(f"a comment mentions at most {MAX_MENTIONS} people, each one once")
    if {int(place) for place in _PLACE.findall(text)} != set(range(1, len(mentions) + 1)):
        raise InvalidComment("the text has @[1] where the first person of `mentions` is named, and so on for each")
    return text


def plain(scope: Sequence[Filter], lines: Mapping[Hierarchy, Lines]) -> tuple[Filter, ...]:
    """The same series in one way of saying it, whatever way the grid was opened to them: a level that says no more
    than a lower one of its hierarchy is left out, and the rest is in order. Every item of a hierarchy is under a node
    of each level, so those under none at one level are those under none at any."""
    by_level: dict[tuple[Hierarchy, int], Filter] = {}
    for one in scope:
        if one.codes == (OUTSIDE,) and one.at.level > 2:
            one = Filter(Level(one.at.hierarchy, 2), one.codes)  # noqa: PLW2901
        place = (one.at.hierarchy, one.at.level)
        codes = set(one.codes) & set(by_level[place].codes) if place in by_level else set(one.codes)
        by_level[place] = Filter(one.at, tuple(sorted(codes)))
    if not all(one.codes for one in by_level.values()):
        raise InvalidComment("no series passes these levels")
    kept = []
    for one in by_level.values():
        below = [
            each for each in by_level.values() if each.at.hierarchy is one.at.hierarchy and each.at.level < one.at.level
        ]
        implied = any(
            all(lines[one.at.hierarchy].at(each, code, one.at.level) in one.codes for code in each.codes)
            for each in below
        )
        if not implied:
            kept.append(one)
    return tuple(sorted(kept, key=lambda one: (one.at.hierarchy.value, one.at.level)))


def key_of(scope: Sequence[Filter], demand_type: DemandType | None) -> str:
    """The same for the same series, as `plain` says them. Periods are not in it: a month shows the comments on its
    weeks."""
    said = [[one.at.hierarchy.value, one.at.level, list(one.codes)] for one in scope]
    return hashlib.sha256(json.dumps([said, demand_type], ensure_ascii=False).encode()).hexdigest()
