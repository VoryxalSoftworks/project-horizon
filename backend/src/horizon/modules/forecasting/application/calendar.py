"""The calendar features of a run: one table for its window and its horizon (04-forecasting-engine §5.1; #98).

The step runs first, before profiling. It writes `calendar_features`, one row per location of the run's series and
period, from the first period of the window to the last of the horizon. Cleansing (profiling, the backtest's
origins and the forecast) reads the periods it explains from this one table (`explained_periods`, #231), and the
backtest's origins and the forecast's horizon read their rows from it, so all of them see the same features.

- **Locations:** those of the snapshot's rows in the window, read from its files; a grain without a
  location has one row per period with a null location, which gets national holidays. A location's state and
  municipality come from master data.
- **Events:** those recorded before the run was registered and before the end of its as-of date (UTC), and not
  deleted by then. So a retry reads the same events, and an event recorded later never reaches the run.
- The table names the calendar's version (`horizon.ml.calendar.VERSION`) in its metadata, not in its inputs: a
  deploy that updates the calendar while a run retries keeps the table the run made.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import aclosing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import Bucket
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml import calendar
from horizon.ml.calendar.ahead import known_ahead
from horizon.ml.calendar.explained import LOCATION, Explained, explained
from horizon.ml.calendar.features import Event, calendar_features
from horizon.ml.panel import AheadFeatures, Panel, complete_periods, periods_after
from horizon.modules.catalog import api as catalog
from horizon.modules.forecasting.application.run_tables import RunTables, read_run_table
from horizon.modules.forecasting.infrastructure import events_table
from horizon.modules.ingestion import api as ingestion

CALENDAR = "calendar_features"
CALENDAR_VERSION = b"horizon.calendar_version"
logger = logging.getLogger("horizon.forecasting")


@dataclass(frozen=True, slots=True)
class CalendarInputs:
    """All that the features depend on besides the calendar's version, master data and events."""

    snapshot_id: UUID
    as_of: date
    window: int
    horizon: int
    known_by: datetime  # events recorded or deleted from then on do not count

    def as_json(self) -> bytes:
        return json.dumps(asdict(self), default=str, sort_keys=True).encode()


def known_by(as_of: date, registered_at: datetime) -> datetime:
    """The end of the as-of date (UTC), or the run's registration if that came first."""
    return min(datetime.combine(as_of + timedelta(days=1), time(), tzinfo=UTC), registered_at)


async def calendar_step(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID, inputs: CalendarInputs
) -> list[str]:
    """Write the run's `calendar_features` and return its name. Repeating it changes nothing."""
    tables = RunTables(TenantLake(storage, context), run_id, inputs.as_json())
    if await tables.finished(CALENDAR) is not None:
        return [CALENDAR]
    snapshot = await ingestion.get_snapshot(unit_of_work, context, inputs.snapshot_id)
    bucket: Bucket = snapshot.grain.bucket
    window = complete_periods(bucket, inputs.as_of, inputs.window)
    periods = np.concatenate([window, periods_after(bucket, window[-1], inputs.horizon)])
    codes = await _locations(storage, context, snapshot, window)
    known = await catalog.read_location_places(unit_of_work, context)
    places = {code: _place(known.get(code) if code is not None else None) for code in codes}
    last = (periods_after(bucket, periods[-1], 1)[0] - np.timedelta64(1, "D")).astype(date)
    async with unit_of_work.transaction(context) as connection:
        found = await events_table.events_known_at(connection, inputs.known_by, periods[0].astype(date), last)
    events = [
        Event(e.kind.value, e.starts_on, e.ends_on, e.recorded_at, e.deleted_at, frozenset(e.location_codes))
        for e in found
    ]
    table = await asyncio.to_thread(calendar_features, periods, bucket, places, events, known_by=inputs.known_by)
    table = table.replace_schema_metadata({CALENDAR_VERSION: calendar.VERSION.encode()})
    digest = hashlib.sha256(json.dumps(sorted(str(e.id) for e in found)).encode()).hexdigest()
    await tables.write(CALENDAR, table)
    logger.info(
        "calendar features made",
        extra={
            "run_id": str(run_id),
            "locations": len(places),
            "locations_without_state": sum(place.state is None for place in places.values()),
            "periods": int(periods.size),
            "events": len(events),
            "events_sha256": digest,
        },
    )
    return [CALENDAR]


async def read_calendar_features(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    """The run's calendar features: every location of its series and every period of its window and horizon."""
    return await read_run_table(storage, context, run_id, CALENDAR)


async def ahead_features(
    storage: ObjectStorage, context: TenantContext, run_id: UUID, panel: Panel, horizon: int
) -> AheadFeatures:
    """The calendar features of the panel's series, for its periods and the `horizon` after them, from the run's
    calendar features: what a global model reads (#27)."""
    table = await read_run_table(storage, context, run_id, CALENDAR)
    return await asyncio.to_thread(known_ahead, table, panel, horizon)


async def explained_periods(storage: ObjectStorage, context: TenantContext, run_id: UUID, panel: Panel) -> Explained:
    """The periods of `panel` that a known event explains, from the run's calendar features."""
    table = await read_run_table(storage, context, run_id, CALENDAR)
    return await asyncio.to_thread(explained, table, panel)


async def _locations(
    storage: ObjectStorage, context: TenantContext, snapshot: ingestion.DemandSnapshot, window: np.ndarray
) -> list[str | None]:
    """The locations of the snapshot's rows in the window; `[None]` for a grain without one. Reads the files of
    the window, checked against their SHA-256 like every read of a snapshot."""
    if LOCATION not in snapshot.grain.keys:
        return [None]
    first, last = window[0].astype(date), window[-1].astype(date)
    wanted = tuple(f for f in snapshot.files if f.periods.last >= first and f.periods.first <= last)
    found: set[str | None] = set()
    async with aclosing(ingestion.read_snapshot(storage, context, replace(snapshot, files=wanted))) as files:
        async for rows in files:
            found.update(pc.unique(rows.column(LOCATION)).to_pylist())
    return sorted(found, key=lambda code: (code is None, code or ""))


def _place(found: tuple[str | None, str | None] | None) -> calendar.Place:
    """The location's place; master data validated it, so a value the calendar refuses means none is used."""
    if found is None:
        return calendar.Place()
    try:
        return calendar.Place(*found)
    except ValueError:
        return calendar.Place()
