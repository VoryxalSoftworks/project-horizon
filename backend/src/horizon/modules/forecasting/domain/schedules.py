"""Forecast run schedules (issue #270, ADR-0020): a tenant's scope runs daily or weekly at a local time.

A scheduled start repeats the scope's published run (its configuration, horizon and grain) on the latest snapshot
of that grain, with the period of the due date as its as-of date: weekly runs stay comparable, and the schedule
holds no configuration to validate. Each due time has its own run id, derived from the tenant, the scope and the
due time, so a start repeated after a crash names the run that is already there.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from horizon.core.canonical.contracts import Bucket
from horizon.core.recurrence import Recurrence
from horizon.modules.forecasting.domain.errors import ForecastingError

SCHEDULE_KIND = "forecast-run"  # the kind of its rows in core.due_work
MISSED_TOPIC = "forecasting.schedule_missed"  # the outbox event of a start that was given up
_RUN_IDS = uuid.UUID("6f1d2c3e-8a47-4b5e-9c61-2d7f0e4a9b38")  # the namespace of scheduled run ids


class ScheduleNotFound(ForecastingError):
    code = "forecast_schedule_not_found"
    status = 404
    title = "Forecast schedule not found"


@dataclass(frozen=True, slots=True)
class RunSchedule:
    scope: str
    recurrence: Recurrence
    paused: bool
    updated_at: datetime
    saved_by: str | None = None  # the user who last saved it, told how its runs end, and of a start given up


def scheduled_run_id(tenant_id: UUID, scope: str, due_at: datetime) -> UUID:
    """The run of `scope` due at `due_at`: one id per due time, the same id when the start is repeated."""
    return uuid.uuid5(_RUN_IDS, f"{tenant_id}:{scope}:{due_at.isoformat()}")


def missed_event_id(tenant_id: UUID, scope: str, due_at: datetime) -> UUID:
    """The event of the start given up at `due_at`: one id per due time, so that giving it up again adds none."""
    return uuid.uuid5(_RUN_IDS, f"{MISSED_TOPIC}:{tenant_id}:{scope}:{due_at.isoformat()}")


def period_start(day: date, bucket: Bucket) -> date:
    """The first day of the period that holds `day`: a run's as-of date (weeks start on Monday)."""
    if bucket == "week":
        return day - timedelta(days=day.weekday())
    if bucket == "month":
        return day.replace(day=1)
    return day


MAX_SCHEDULES = 100  # per tenant: each is a row every tenant's scheduler shares


class ScheduleLimitReached(ForecastingError):
    code = "schedule_limit_reached"
    status = 409
    title = "Forecast schedule limit reached"


class InvalidSchedule(ForecastingError):
    code = "invalid_schedule"
    status = 422
    title = "Forecast schedule is not valid"
