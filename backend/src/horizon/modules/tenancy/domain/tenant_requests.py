"""A request for a tenant: what a platform admin asked for, and how it goes (issue #550, ADR-0031)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import UUID

RequestState = Literal["waiting", "creating", "done", "failed"]

ATTEMPT_TIMEOUT = timedelta(minutes=2)  # one attempt, all of its calls
LEASE = timedelta(minutes=5)  # longer than an attempt, so nobody takes a request that somebody still works on
WAITS = tuple(timedelta(seconds=seconds) for seconds in (30, 60, 120, 300, 600))  # after each attempt that failed
MAX_ATTEMPTS = len(WAITS) + 1
OPEN_AT_MOST = 20  # requests that have not ended; the trigger `tenant_requests_cap` says the same
A_DAY_AT_MOST = 50  # requests begun in 24 hours: what a console that is taken over could have made
LATE = timedelta(minutes=5)  # after it was due, a request that nobody took says so
LOOK_AGAIN = timedelta(minutes=10)  # when that is reached
KEPT = timedelta(days=90)  # after it ended; the policy `provisioner_forgets` says the same


class Reason(StrEnum):
    """Why a request failed, or still waits. The console's app has words for each."""

    SLUG_TAKEN = "slug_taken"
    ORGANIZATION_CONFLICT = "organization_conflict"
    INVALID_REQUEST = "invalid_request"  # what the console let through and the provisioner did not
    IDENTITY_PROVIDER_REFUSED = "identity_provider_refused"  # its secret or its roles
    IDENTITY_PROVIDER_UNAVAILABLE = "identity_provider_unavailable"
    KEY_SERVICE_UNAVAILABLE = "key_service_unavailable"
    CLICKHOUSE_UNAVAILABLE = "clickhouse_unavailable"  # no worker made the tenant's users there in time
    CLICKHOUSE_REFUSED = "clickhouse_refused"  # not given since #608; requests that ended before may have it
    DAILY_LIMIT = "daily_limit"  # it only waits
    UNEXPECTED = "unexpected"


# What another attempt can cure. Anything else fails at once.
PASSING = frozenset(
    {
        Reason.IDENTITY_PROVIDER_UNAVAILABLE,
        Reason.KEY_SERVICE_UNAVAILABLE,
        Reason.CLICKHOUSE_UNAVAILABLE,
        Reason.CLICKHOUSE_REFUSED,
        Reason.UNEXPECTED,
    }
)

# These end a request before anything was made, so they do not count for the day: fifty tries with a wrong secret do not
# stop everybody for 24 hours.
MADE_NOTHING = frozenset(
    {
        Reason.SLUG_TAKEN,
        Reason.INVALID_REQUEST,
        Reason.ORGANIZATION_CONFLICT,
        Reason.IDENTITY_PROVIDER_REFUSED,
        Reason.IDENTITY_PROVIDER_UNAVAILABLE,
    }
)


@dataclass(frozen=True, slots=True)
class TenantRequest:
    id: UUID
    slug: str
    name: str
    requested_by: str  # the platform admin's id in their realm
    requested_at: datetime
    state: RequestState
    reason: Reason | None
    attempts: int
    next_attempt_at: datetime
    ended_at: datetime | None
    late: bool = False  # it is due since `LATE`, and nobody took it
    # Only the console looks for these two.
    tenant_id: UUID | None = None  # the tenant that this request, or another for the same one, made
    repeated_by: UUID | None = None  # the last request for the same slug and name, when it is a later one


@dataclass(frozen=True, slots=True)
class Backlog:
    """How long the requests that have not ended wait, in seconds; 0 without one."""

    lag: float  # since the one that is due the longest fell due
    waiting: float  # since the oldest was asked for, whatever it waits for: its turn, an outage, the limit of a day


def wait_after(reason: Reason, attempts: int) -> timedelta | None:
    """How long until the next attempt, after `attempts` of them; None when there is none."""
    if reason not in PASSING or attempts >= MAX_ATTEMPTS:
        return None
    return WAITS[attempts - 1]
