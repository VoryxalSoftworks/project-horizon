"""When somebody is told of a deadline (issue #45): a day before it, and as it passes.

A module that has deadlines keeps a row of `core.due_work` for each open one, due at `first_look`. When the scheduler
starts it, `look` says what is to be told now and when to look again. The module writes the outbox event under
`event_id`, so a look that is repeated writes nothing."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum

AHEAD = timedelta(hours=24)
_EVENTS = uuid.UUID("0c6f7a1e-3b52-4d8e-9a47-5e1d2b9c8f60")  # namespace of the ids of reminders


class Phase(StrEnum):
    SOON = "soon"
    PASSED = "passed"


def first_look(due_at: datetime, now: datetime) -> datetime:
    """A day before the deadline; now, when less than a day is left; at the deadline, once it has passed (a stage
    that is reopened late is told so at once)."""
    return max(due_at - AHEAD, min(now, due_at))


def look(due_at: datetime, now: datetime) -> tuple[Phase | None, datetime | None]:
    """What to tell at `now`, and when to look again. After an outage only what still holds is told."""
    if now >= due_at:
        return Phase.PASSED, None
    if now >= due_at - AHEAD:
        return Phase.SOON, due_at
    return None, due_at - AHEAD


def event_id(item: str, round_: int, due_at: datetime, phase: Phase) -> uuid.UUID:
    """One event for each phase of a deadline, in each round. Another deadline or round is told again."""
    return uuid.uuid5(_EVENTS, f"{item}:{round_}:{due_at.astimezone(UTC).isoformat()}:{phase.value}")
