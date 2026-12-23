"""The queue that loads into ClickHouse run on, and the bounds of one load (02-data-platform §4)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from temporalio import activity
from temporalio.common import RetryPolicy

PROJECTION_TASK_QUEUE = "horizon-projection-load"  # its workers hold ClickHouse
LOAD_ATTEMPT = timedelta(minutes=30)
LOAD_WINDOW = timedelta(hours=1)  # waiting for a load worker and for the tenant's earlier load included
LOAD_HEARTBEAT_TIMEOUT = timedelta(minutes=2)
# Bounded by LOAD_WINDOW, not by attempts: ClickHouse runs one load at a time per tenant, and a second one is refused
# and asks again until the first ends.
LOAD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1), backoff_coefficient=2.0, maximum_interval=timedelta(minutes=1)
)
_BEAT_EVERY_SECONDS = 30.0  # well inside the heartbeat timeout


@asynccontextmanager
async def heartbeats() -> AsyncIterator[None]:
    """Heartbeat while the block runs, also during one long insert: a lost worker is noticed in minutes, and a
    cancellation reaches the activity."""

    async def beat() -> None:
        while True:
            await asyncio.sleep(_BEAT_EVERY_SECONDS)
            activity.heartbeat()

    activity.heartbeat()
    beats = asyncio.create_task(beat())
    try:
        yield
    finally:
        beats.cancel()
