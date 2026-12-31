"""How much a tenant's forecast runs may take: series in one run, and runs at once (issue #284)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID


class RunIsOver(Exception):  # noqa: N818 - not an error: nothing is left to start
    """The run that was to be started has been started before, and its workflow has ended."""


LOCK_WAIT = timedelta(seconds=2)  # how long a start waits for another of its tenant, which waits for Temporal
STARTS_KEPT = timedelta(days=2)  # rows of `run_starts`; a start repeated later than that finds its workflow
WAIT_FOR_PLACE = timedelta(minutes=15)  # until a scheduled start without a place is looked at again


@dataclass(frozen=True, slots=True)
class RunCaps:
    """The caps that a start is held to."""

    series_per_run: int
    run_concurrency: int  # runs of one tenant that did not end


@dataclass(frozen=True, slots=True)
class RunPlace:
    """The place of a run among its tenant's runs at once. Every start needs one, and only
    `application.run_places.start_in_place` makes them (a test looks for others), so no way to start skips the caps."""

    run_id: UUID
    max_series: int  # the worker holds the run to it
