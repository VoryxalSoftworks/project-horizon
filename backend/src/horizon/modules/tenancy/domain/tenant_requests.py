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
OPEN_AT_MOST = 20  # requests that have not ended
A_DAY_AT_MOST = 50  # requests carried out in 24 hours: what a console that is taken over could ask for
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
    CLICKHOUSE_UNAVAILABLE = "clickhouse_unavailable"
    DAILY_LIMIT = "daily_limit"  # it only waits
    UNEXPECTED = "unexpected"


# What another attempt can cure. Anything else fails at once.
PASSING = frozenset(
    {
        Reason.IDENTITY_PROVIDER_UNAVAILABLE,
        Reason.KEY_SERVICE_UNAVAILABLE,
        Reason.CLICKHOUSE_UNAVAILABLE,
        Reason.UNEXPECTED,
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
    tenant_id: UUID | None = None  # the tenant of this slug and name; only the console looks for it


def wait_after(reason: Reason, attempts: int) -> timedelta | None:
    """How long until the next attempt, after `attempts` of them; None when there is none."""
    if reason not in PASSING or attempts >= MAX_ATTEMPTS:
        return None
    return WAITS[attempts - 1]
