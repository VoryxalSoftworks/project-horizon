"""The locks of a plan version (issue #506, 05-planning-engine §5.6): cells that no edit may change. Pure.

A lock is an event of the log, with a scope and periods as an edit has, and an unlock takes it away. An edit obeys the
locks that are in force at its place in the log, whatever comes after it.

What is asked of a series is which locks cover it. Each lock is a bit of a number: for every level that a lock names,
`Lookup` says which locks a code passes, and the locks that a series passes at every level are those that cover it. So
the cost for a series is that of a few lookups, however many locks there are.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from urllib.parse import quote

from horizon.modules.planning.domain.edits import Change
from horizon.modules.planning.domain.errors import TooManyLocks
from horizon.modules.planning.domain.grid import Hierarchy, Level

MAX_LOCKS = 200  # in force in a version: they are the bits of a number of 256
MAX_CHARACTERS = 100_000  # of one list of codes, or of bits, on its way to ClickHouse, which takes 131,072


@dataclass(frozen=True, slots=True)
class Lookup:
    """Which locks each code of a level passes. `bits[0]` is that of the codes that no lock names, and `places` says
    where that of each code of `codes` is."""

    codes: tuple[str, ...]
    places: tuple[int, ...]
    bits: tuple[int, ...]

    def of(self, code: str) -> int:
        return self.bits[self.places[self.codes.index(code)]] if code in self.codes else self.bits[0]


@dataclass(frozen=True, slots=True)
class Locks:
    """Some locks, the first one as the lowest bit."""

    levels: Mapping[Level, Lookup]
    demand_types: Lookup | None  # None: none of them names one
    periods: tuple[tuple[date, date], ...]  # the start of the first and of the last period of each

    @classmethod
    def of(cls, locks: Sequence[Change]) -> Locks:
        named: dict[Level, dict[int, set[str]]] = defaultdict(dict)
        types: dict[int, set[str]] = {}
        for place, lock in enumerate(locks):
            for one in lock.scope:  # a level may be there twice: its row's and a filter's, and a series passes both
                codes = named[one.at].get(place)
                named[one.at][place] = set(one.codes) if codes is None else codes & set(one.codes)
            if lock.demand_type is not None:
                types[place] = {lock.demand_type.value}
        return cls(
            {level: _lookup(codes, len(locks)) for level, codes in named.items()},
            _lookup(types, len(locks)) if types else None,
            tuple((lock.first, lock.last) for lock in locks),
        )

    def at(self, start: date) -> int:
        """The locks that hold the period starting on this day."""
        return sum(1 << place for place, (first, last) in enumerate(self.periods) if first <= start <= last)

    def outside(self, hierarchy: Hierarchy) -> int:
        """Those that a series passes above level 1 of the hierarchy when it is under none of its nodes."""
        found = (1 << len(self.periods)) - 1
        for level, lookup in self.levels.items():
            if level.hierarchy is hierarchy and level.level > 1:
                found &= lookup.of("")
        return found


def named[T](locks: Sequence[T], bits: int) -> list[T]:
    """Those of the locks whose bits are in the number, the first one as the lowest."""
    return [lock for place, lock in enumerate(locks) if bits >> place & 1]


def _lookup(codes: Mapping[int, set[str]], locks: int) -> Lookup:
    """`codes`: those that each lock names, by its bit. A lock that names none lets every code pass."""
    default = sum(1 << place for place in range(locks) if place not in codes)
    passed: dict[str, int] = defaultdict(lambda: default)
    for place, each in codes.items():
        for code in each:
            passed[code] |= 1 << place
    ordered = sorted(passed)
    bits = [default, *sorted({passed[code] for code in ordered} - {default})]
    where = {one: place for place, one in enumerate(bits)}
    return Lookup(tuple(ordered), tuple(where[passed[code]] for code in ordered), tuple(bits))


def check_room(locks: Sequence[Change]) -> None:
    """Whether a version can have all of these in force. Raises TooManyLocks."""
    if len(locks) > MAX_LOCKS:
        raise TooManyLocks(f"a plan version has at most {MAX_LOCKS} locks in force: lock a group, or unlock some")
    for lookup in Locks.of(locks).levels.values():
        codes = sum(len(quote(code, safe="")) + 3 for code in lookup.codes)
        if max(codes, sum(len(str(one)) + 1 for one in lookup.bits)) > MAX_CHARACTERS:
            raise TooManyLocks("the locks of the plan version name too many codes: lock nodes higher up")
