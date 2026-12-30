"""When a purchase calculation starts by itself (06-inventory-optimization §6, issue #553).

A new calculation makes the open proposals of the one before expire. So one that nobody asked for waits until the events
that want it are over, and until nobody is deciding."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

START_KIND = "replenishment-start"  # of the tenant's row of `core.due_work`; its trigger writes it
START_ITEM = "purchases"  # the one item of the kind per tenant
URGENT_TOPIC = "inventory.urgent_purchases_found"

SETTLE = timedelta(minutes=10)  # without another event
SETTLE_AT_MOST = timedelta(hours=1)  # since the first one
UNDISTURBED = timedelta(minutes=30)  # without a decision
WAIT_AT_MOST = timedelta(hours=8)  # for whoever decides, since the first event
LOOK = timedelta(minutes=2)  # between looks at what is not ready: a calculation that runs, a plan that loads
GIVE_UP = timedelta(hours=24)  # on a plan that does not load, since the first event


@dataclass(frozen=True, slots=True)
class Wanted:
    """The events that want a calculation: when the first and the last of them came."""

    first: datetime
    last: datetime


@dataclass(frozen=True, slots=True)
class Inputs:
    """What a calculation is made from. No balances: nobody told of any yet."""

    plan_version_id: UUID
    edits_seq: int
    balance_snapshot_id: UUID | None
    balance_day: date | None


@dataclass(frozen=True, slots=True)
class Automation:
    """A tenant's row."""

    automatic: bool
    wanted: Wanted | None
    balance_snapshot_id: UUID | None  # the newest that an event told of
    balance_day: date | None
    decided_at: datetime | None  # when somebody last decided on a suggestion, or released some


def settled_at(wanted: Wanted) -> datetime:
    """When the events are over."""
    return min(wanted.last + SETTLE, wanted.first + SETTLE_AT_MOST)


def may_start_at(wanted: Wanted, decided_at: datetime | None) -> datetime:
    """The earliest time to start, as far as is known now."""
    settled = settled_at(wanted)
    if decided_at is None:
        return settled
    return max(settled, min(decided_at + UNDISTURBED, wanted.first + WAIT_AT_MOST))


def newer(snapshot_id: UUID, day: date, than_id: UUID | None, than_day: date | None) -> bool:
    """Whether these balances are used in place of the others: those of the latest day, and of its latest version. The
    ids of snapshots grow with time."""
    if than_id is None or than_day is None:
        return True
    return (day, snapshot_id) > (than_day, than_id)


def is_new(now: Inputs, last: Inputs | None) -> bool:
    """Whether a calculation from `now` can differ from the last one that completed."""
    if last is None or (now.plan_version_id, now.edits_seq) != (last.plan_version_id, last.edits_seq):
        return True
    if now.balance_snapshot_id is None or now.balance_day is None:
        return False
    return newer(now.balance_snapshot_id, now.balance_day, last.balance_snapshot_id, last.balance_day)
