"""The queue that loads into ClickHouse run on, and the bounds of one load (02-data-platform §4)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from temporalio import activity

PROJECTION_TASK_QUEUE = "horizon-projection-load"  # its workers hold ClickHouse
LOAD_ATTEMPT = timedelta(minutes=30)
LOAD_WINDOW = timedelta(hours=1)  # waiting for a load worker and for the tenant's earlier load included
LOAD_HEARTBEAT_TIMEOUT = timedelta(minutes=2)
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
