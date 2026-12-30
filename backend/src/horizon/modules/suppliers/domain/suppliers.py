"""Suppliers, their people, what is shared with them and the copies that were sent (issue #145, 08 §2.4)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import UUID

from horizon.modules.suppliers.domain.errors import InvalidSupplierShare

Locale = Literal["pt-BR", "en", "es-419"]

MAX_SUPPLIERS = 500  # in use, of a tenant
MAX_PEOPLE = 20  # with access or invited, of a supplier
MAX_SHARES = 5  # in use, of a supplier
MAX_ITEMS = 2_000  # of a share
MAX_LOCATIONS = 200
MAX_PERIODS = 52
MAX_LINES = 5_000  # of a copy
MAX_TENANT_LINES = 100_000  # of all the shares in use of a tenant
MAX_AT_ONCE = 200  # copies that one request prepares or sends
LINES_KEPT = timedelta(days=90)  # after a copy was replaced or withdrawn (the policy of `copy_lines` has it too)


@dataclass(frozen=True, slots=True)
class Supplier:
    id: UUID
    code: str
    name: str
    created_at: datetime
    ended_at: datetime | None
    people: int = 0  # with access or invited
    shares: int = 0  # in use


class PersonState(StrEnum):
    INVITING = "inviting"  # the account is being made, or the mail sent
    INVITED = "invited"
    ACTIVE = "active"
    ENDED = "ended"
    FAILED = "failed"  # nobody could be invited at the address


@dataclass(frozen=True, slots=True)
class Person:
    id: UUID
    supplier_id: UUID
    email: str | None  # cleared once an ended access is done
    locale: str
    person_id: str | None  # the account
    invited_at: datetime
    answer_by: datetime
    mailed_at: datetime | None
    accepted_at: datetime | None
    ends_at: datetime
    ended_at: datetime | None
    error_code: str | None

    def over(self, now: datetime) -> bool:
        """Whether its time is over, also when nobody has written that down."""
        return self.ended_at is not None or now >= self.until

    @property
    def until(self) -> datetime:
        """When it ends by itself."""
        return self.ends_at if self.accepted_at is not None else self.answer_by

    def state(self, now: datetime) -> PersonState:
        if self.error_code is not None:
            return PersonState.FAILED
        if self.over(now):
            return PersonState.ENDED
        if self.accepted_at is not None:
            return PersonState.ACTIVE
        return PersonState.INVITING if self.mailed_at is None else PersonState.INVITED


class Step(StrEnum):
    """What the identity worker does for a person."""

    FIND_ACCOUNT = "find_account"  # or make it
    MAIL = "mail"
    END = "end"  # its time is over, and nobody has written that down
    FORGET = "forget"  # the address, and the account that no customer has


@dataclass(frozen=True, slots=True)
class ShareItem:
    item_code: str
    own_code: str | None = None  # the supplier's own code for it


@dataclass(frozen=True, slots=True)
class ShareTerms:
    """What a share says. `locations` None: all of them, added up."""

    name: str
    scope: str
    by_location: bool
    locations: tuple[str, ...] | None
    periods: int
    items: tuple[ShareItem, ...]

    @property
    def lines(self) -> int:
        """The most lines a copy of it has."""
        return len(self.items) * (len(self.locations) if self.by_location and self.locations else 1)

    def check(self) -> None:
        """Raises InvalidSupplierShare."""
        if len({item.item_code for item in self.items}) != len(self.items):
            raise InvalidSupplierShare("an item comes once in a share")
        if self.locations is not None and len(set(self.locations)) != len(self.locations):
            raise InvalidSupplierShare("a location comes once in a share")
        if self.by_location and self.locations is None:
            raise InvalidSupplierShare("a share by location names its locations")
        if self.lines > MAX_LINES:
            raise InvalidSupplierShare(f"a copy has at most {MAX_LINES} lines: items times locations")


@dataclass(frozen=True, slots=True)
class Share:
    id: UUID
    supplier_id: UUID
    name: str
    scope: str
    by_location: bool
    locations: tuple[str, ...] | None
    periods: int
    revision: int
    lines: int
    created_at: datetime
    changed_at: datetime | None
    ended_at: datetime | None

    @property
    def tag(self) -> str:
        return str(self.revision)


class CopyStatus(StrEnum):
    PREPARING = "preparing"
    READY = "ready"  # a planner looks at it before it goes out
    FAILED = "failed"
    OPEN = "open"  # the supplier reads it
    REPLACED = "replaced"  # by a later one of its share
    WITHDRAWN = "withdrawn"


@dataclass(frozen=True, slots=True)
class Copy:
    id: UUID
    share_id: UUID
    supplier_id: UUID
    share_revision: int
    name: str
    by_location: bool
    plan_version_id: UUID
    plan_published_at: datetime
    edits_seq: int
    status: CopyStatus
    error_code: str | None
    starts: tuple[date, ...] | None  # the first day of each period, and the day after the last one
    lines: int | None
    missing: tuple[str, ...] | None  # items of the share that the plan does not have
    missing_locations: tuple[str, ...] | None  # locations where the plan has none of its items
    requested_by: str
    requested_at: datetime
    sent_by: str | None
    sent_at: datetime | None
    closed_at: datetime | None
    lines_deleted_at: datetime | None
    openings: int = 0  # people of the supplier who opened it
    first_opened_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CopyLine:
    place: int
    item_code: str
    own_code: str | None
    description: str | None
    unit: str | None
    location_code: str | None
    location_name: str | None
    quantities: Sequence[float]


@dataclass(frozen=True, slots=True)
class PublishedPlan:
    """The plan of a scope that was published last, as a copy takes it."""

    version_id: UUID
    published_at: datetime
    edits_seq: int


@dataclass(frozen=True, slots=True)
class Customer:
    """A tenant that let a person in, or invited them: what the person sees of it."""

    tenant_id: UUID
    customer: str
    supplier: str
    accepted: bool
    answer_by: datetime
    ends_at: datetime


@dataclass(frozen=True, slots=True)
class SentCopy:
    """An open copy as the supplier's person sees it."""

    id: UUID
    name: str
    by_location: bool
    starts: tuple[date, ...]
    lines: int
    plan_published_at: datetime
    sent_at: datetime
