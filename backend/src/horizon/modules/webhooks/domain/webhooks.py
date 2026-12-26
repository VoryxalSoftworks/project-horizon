"""Endpoints, the events they get, and how often a delivery is tried (issue #133)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID


class EventType(StrEnum):
    """What an endpoint subscribes to. Part of the API: never renamed."""

    RUN_COMPLETED = "forecast_run.completed"
    RUN_FAILED = "forecast_run.failed"
    PLAN_PUBLISHED = "plan_version.published"


@dataclass(frozen=True, slots=True)
class Source:
    """The event a type comes from, and the fields of its payload that go out: ids and versions, never a value, a
    name a user typed or a user's id."""

    type: EventType
    fields: tuple[str, ...]


# By outbox topic. The `api` of forecasting needs the `ml` group, so its topics are repeated (a test keeps them equal).
SOURCES: Mapping[str, Source] = {
    "forecasting.run_completed": Source(EventType.RUN_COMPLETED, ("run_id", "scope")),
    "forecasting.run_failed": Source(EventType.RUN_FAILED, ("run_id", "scope")),
    "planning.version_published": Source(EventType.PLAN_PUBLISHED, ("plan_version_id", "version", "run_id", "scope")),
}
MAX_ENDPOINTS = 10  # of a tenant
RETENTION = timedelta(days=90)  # the log of deliveries
SECRET_OVERLAP = timedelta(hours=24)  # how long a replaced secret still signs (the migration's trigger repeats it)

type Data = Mapping[str, str | int]


@dataclass(frozen=True, slots=True)
class Endpoint:
    """An endpoint as its tenant's admins see it: never the secret."""

    id: UUID
    url: str = field(repr=False)  # may carry a token
    events: tuple[EventType, ...]
    created_by: str
    created_at: datetime
    failing_since: datetime | None  # the first failure since the last success
    disabled_at: datetime | None  # switched off, because it kept failing


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"  # the endpoint answered 2xx
    FAILED = "failed"  # no attempt is left, or the endpoint was switched off


@dataclass(frozen=True, slots=True)
class Delivery:
    """A row of the log: one event for one endpoint."""

    id: UUID
    endpoint_id: UUID
    event_id: UUID
    type: EventType
    status: DeliveryStatus
    attempts: int
    next_attempt_at: datetime | None  # None once it ended
    response_status: int | None  # of the last attempt that got an answer
    error_code: str | None  # of the last attempt that failed
    created_at: datetime
    finished_at: datetime | None


def body_of(event_id: UUID, event: EventType, created_at: datetime, data: Data) -> bytes:
    """The request's body: the same bytes in every attempt."""
    made = created_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    message = {"id": str(event_id), "type": event.value, "created_at": made, "data": dict(sorted(data.items()))}
    return json.dumps(message, separators=(",", ":")).encode()


# How long after each attempt the next one waits: eight attempts, the last about 22 hours after the first.
WAITS = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=3),
    timedelta(hours=6),
    timedelta(hours=12),
)
MAX_ATTEMPTS = len(WAITS) + 1
MAX_AGE = timedelta(days=2)  # after a long outage, older events are not sent any more; the log still shows them
FAILING_LIMIT = timedelta(days=3)  # without a success, before a delivery that ends switches the endpoint off


def wait_after(attempt: int) -> timedelta:
    """How long after `attempt` (1 for the first) the delivery is due again. After the last one it is due once more,
    only to be ended if nobody recorded how that attempt went."""
    return WAITS[min(attempt, len(WAITS)) - 1]
