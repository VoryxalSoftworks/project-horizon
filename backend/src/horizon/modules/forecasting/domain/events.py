"""Tenant events: holidays, promotions, campaigns, closures and others that a tenant records (01-domain-model,
`Event`; 04-forecasting-engine §5.1; #98).

An event is never changed. A change is a deletion and a new event, so a run reads the events known at its as-of
date: recorded by then and not deleted by then.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

from horizon.modules.forecasting.domain.errors import InvalidEvent

MAX_DAYS = 367  # an event spans at most a year and a day, both ends included
MAX_NAME = 200
MAX_LOCATIONS = 1_000  # locations one event names; none means every location
MAX_ACTIVE = 10_000  # events a tenant has that are not deleted
_CODE = re.compile(r"[^\s\x00](?:[^\x00]{0,62}[^\s\x00])?")  # a business code (canonical contracts)


class EventKind(StrEnum):
    HOLIDAY = "holiday"
    PROMOTION = "promotion"
    CAMPAIGN = "campaign"
    CLOSURE = "closure"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class EventRecord:
    id: UUID
    kind: EventKind
    name: str
    starts_on: date
    ends_on: date  # inclusive
    location_codes: tuple[str, ...]  # empty: every location
    recorded_at: datetime
    deleted_at: datetime | None


def check_event(name: str, starts_on: date, ends_on: date, location_codes: tuple[str, ...]) -> None:
    """Raise InvalidEvent unless the event keeps every rule. Messages never repeat a value."""
    if not name.strip() or len(name) > MAX_NAME or "\x00" in name:
        raise InvalidEvent(f"a name has 1 to {MAX_NAME} characters, not only spaces")
    if ends_on < starts_on:
        raise InvalidEvent("an event ends on or after the day it starts")
    if (ends_on - starts_on).days + 1 > MAX_DAYS:
        raise InvalidEvent(f"an event spans at most {MAX_DAYS} days")
    if len(location_codes) > MAX_LOCATIONS:
        raise InvalidEvent(f"an event names at most {MAX_LOCATIONS} locations")
    if len(set(location_codes)) != len(location_codes):
        raise InvalidEvent("an event names each location once")
    if not all(_CODE.fullmatch(code) for code in location_codes):
        raise InvalidEvent("a location code has 1 to 64 characters, no surrounding spaces")
