"""The Brazilian calendar of a location: its holidays and the commercial dates (04-forecasting-engine §5.1; #98).

- **National and state holidays** come from the `holidays` package (`public` category), which keeps each
  holiday's years: Consciência Negra is national from 2024, for example.
- **Optional days** (`optional`): Carnaval, Ash Wednesday, Corpus Christi, Christmas Eve and New Year's Eve, and
  the public servants' day. Retail usually closes or slows on them and industry often does not, so they are a
  kind of their own and the models learn what they mean for each tenant.
- **Municipal holidays** come from `municipal.toml`, by IBGE code: fixed dates, starting with the state capitals,
  each with its sources.
- **Commercial dates** are rules kept here: Dia das Mães and Dia dos Pais, Dia dos Namorados, Dia das Crianças,
  Black Friday and Natal.

A day that is a holiday of several kinds counts once, as the first of `KINDS`. `VERSION` names the package's
version and the file's SHA-256, so a run records the calendar it used.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Literal

import holidays as holiday_rules

from horizon.core.canonical.contracts import MUNICIPALITY_CODE, STATE_CODES

Kind = Literal["national", "state", "municipal", "optional"]
KINDS: tuple[Kind, ...] = ("national", "state", "municipal", "optional")
FIRST_YEAR, LAST_YEAR = 1950, 2100  # years a calendar is built for
_MUNICIPAL = Path(__file__).with_name("municipal.toml")


@dataclass(frozen=True, slots=True)
class Place:
    """Where a location is. Without a state it has national holidays only; the municipality's code, when known,
    adds its municipal holidays, and its first two digits name the state."""

    state: str | None = None
    municipality_code: str | None = None

    def __post_init__(self) -> None:
        if self.state is not None and self.state not in STATE_CODES:
            raise ValueError("unknown state")  # never the value: it is the tenant's data
        if self.municipality_code is not None:
            if not re.fullmatch(MUNICIPALITY_CODE, self.municipality_code):
                raise ValueError("a municipality code is 7 digits (IBGE)")
            state = _STATE_OF[self.municipality_code[:2]] if self.municipality_code[:2] in _STATE_OF else None
            if state is None or (self.state is not None and self.state != state):
                raise ValueError("the municipality code is not in the state")
            object.__setattr__(self, "state", state)


@dataclass(frozen=True, slots=True)
class Holiday:
    day: date
    kind: Kind
    name: str


def shared_place(place: Place) -> Place:
    """The place with the same holidays: the municipality only when the calendar has holidays of its own for it.
    Locations in the same state share their work then, and caches hold one entry per state and capital."""
    if place.municipality_code is None or place.municipality_code in MUNICIPAL:
        return place
    return Place(place.state)


def holidays(place: Place, first_year: int, last_year: int) -> tuple[Holiday, ...]:
    """Every holiday of `place` from `first_year` to `last_year`, inclusive, in date order, one per day."""
    _check_years(first_year, last_year)
    shared = shared_place(place)
    return tuple(
        holiday
        for year in range(first_year, last_year + 1)
        for holiday in _holidays_of_year(shared.state, shared.municipality_code, year)
    )


def _second_sunday(month: int) -> Callable[[int], date]:
    def rule(year: int) -> date:
        first = date(year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7)

    return rule


def _black_friday(year: int) -> date:
    first = date(year, 11, 1)
    fourth_thursday = first + timedelta(days=(3 - first.weekday()) % 7 + 21)
    return fourth_thursday + timedelta(days=1)


COMMERCIAL_DATES: dict[str, Callable[[int], date]] = {
    "mothers_day": _second_sunday(5),
    "valentines_day": lambda year: date(year, 6, 12),  # Dia dos Namorados
    "fathers_day": _second_sunday(8),
    "childrens_day": lambda year: date(year, 10, 12),
    "black_friday": _black_friday,
    "christmas": lambda year: date(year, 12, 25),
}


def commercial_dates(name: str, first_year: int, last_year: int) -> tuple[date, ...]:
    """The days of commercial date `name` from `first_year` to `last_year`, inclusive."""
    _check_years(first_year, last_year)
    rule = COMMERCIAL_DATES[name]
    return tuple(rule(year) for year in range(first_year, last_year + 1))


@dataclass(frozen=True, slots=True)
class _Municipal:
    month: int
    day: int
    name: str
    since: int
    until: int


def _load_municipal(text: bytes) -> dict[str, tuple[_Municipal, ...]]:
    found: dict[str, list[_Municipal]] = {}
    for entry in tomllib.loads(text.decode("utf-8"))["holiday"]:
        code = str(entry["municipality"])
        if not re.fullmatch(MUNICIPALITY_CODE, code) or code[:2] not in _STATE_OF:
            raise ValueError(f"municipal.toml: {code} is not an IBGE municipality code")
        month, day = (int(part) for part in str(entry["day"]).split("-"))
        date(2000, month, day)  # a real day (2000 is a leap year); raises otherwise
        if not entry.get("sources"):
            raise ValueError(f"municipal.toml: a holiday of {code} names no source")
        since, until = int(entry.get("since", FIRST_YEAR)), int(entry.get("until", LAST_YEAR))
        found.setdefault(code, []).append(_Municipal(month, day, str(entry["name"]), since, until))
    return {code: tuple(entries) for code, entries in found.items()}


_STATE_OF = {prefix: state for state, prefix in STATE_CODES.items()}
_MUNICIPAL_BYTES = _MUNICIPAL.read_bytes()
MUNICIPAL = _load_municipal(_MUNICIPAL_BYTES)
VERSION = f"holidays {installed_version('holidays')}; municipal {hashlib.sha256(_MUNICIPAL_BYTES).hexdigest()[:16]}"


def _check_years(first_year: int, last_year: int) -> None:
    if not FIRST_YEAR <= first_year <= last_year <= LAST_YEAR:
        raise ValueError(f"years run from {FIRST_YEAR} to {LAST_YEAR}, first before last")


@lru_cache(maxsize=8192)  # (state or capital) × year: 54 places over 150 years fit
def _holidays_of_year(state: str | None, municipality: str | None, year: int) -> tuple[Holiday, ...]:
    national = holiday_rules.country_holidays("BR", years=year, language="pt_BR")
    found: dict[date, Holiday] = {day: Holiday(day, "national", str(name)) for day, name in national.items()}
    if state is not None:
        regional = holiday_rules.country_holidays("BR", subdiv=state, years=year, language="pt_BR")
        for day, name in regional.items():
            found.setdefault(day, Holiday(day, "state", str(name)))
    for entry in MUNICIPAL.get(municipality or "", ()):
        if entry.since <= year <= entry.until and ((entry.month, entry.day) != (2, 29) or _leap(year)):
            day = date(year, entry.month, entry.day)
            found.setdefault(day, Holiday(day, "municipal", entry.name))
    optional = holiday_rules.country_holidays("BR", years=year, categories=("optional",), language="pt_BR")
    for day, name in optional.items():
        found.setdefault(day, Holiday(day, "optional", str(name)))
    return tuple(sorted(found.values(), key=lambda holiday: holiday.day))


def _leap(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
