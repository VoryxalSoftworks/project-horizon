"""Peaks that a known event explains stay in the training target (#231), through a whole run: the calendar step,
then profiling, the backtest and the forecast. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta

import pyarrow as pa
import pyarrow.compute as pc
import pytest
from sqlalchemy import text
from test_backtest_runs import WEEKS, week
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, RUN_SETTINGS, manifest
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.application.events import record_event_in
from horizon.modules.forecasting.domain.events import EventKind

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

# Weeks without a national holiday or a commercial date in 2026 (from 5 January).
PROMOTION, LATE, ERROR = 9, 13, 19


def history() -> bytes:
    rows = ["sku,week,qty"]
    for number in range(WEEKS):
        rows.append(f"P,{week(number)},{200 if number in (PROMOTION, LATE, ERROR) else 10 + number % 2}")
    return ("\n".join(rows) + "\n").encode()


async def record(
    tenant: TenantContext, kind: EventKind, name: str, number: int, *, recorded_on: date | None = None
) -> None:
    """Record an event over week `number`; `recorded_on` backdates it, as the run's as-of date is in the past."""
    async with runtime(API) as (work, _), work.transaction(tenant) as connection:
        start = week(number)
        made = await record_event_in(connection, tenant, kind, name, start, start + timedelta(days=2), (), actor=ACTOR)
    if recorded_on is not None:
        async with runtime(ADMIN) as (owner, _), owner.transaction(tenant) as connection:
            await connection.execute(
                text("UPDATE forecasting.events SET recorded_at = :at WHERE id = :id"),
                {"at": datetime.combine(recorded_on, time(), tzinfo=UTC), "id": made.id},
            )


def peaks(corrections: pa.Table) -> dict[int, tuple[str, str | None, float]]:
    """By week number: the reason, the event and the corrected quantity."""
    found: dict[int, tuple[str, str | None, float]] = {}
    for row in corrections.to_pylist():
        number = (row["period_start"] - week(0)).days // 7
        found[number] = (row["reason"], row["event"], row["corrected_quantity"])
    return found


def run_with(tenants: list[TenantContext], settings: forecasting.RunSettings) -> tuple[pa.Table, pa.Table]:
    async def main() -> tuple[pa.Table, pa.Table]:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        await record(acme, EventKind.PROMOTION, "Semana do cliente", PROMOTION, recorded_on=week(0))
        plan = forecasting.RunManifest("default", snapshot.id, manifest(snapshot.id).as_of, 6, settings.configuration())
        async with runtime(WORKER) as (work, storage):
            run_id = uuid.uuid4()
            await runs.register_run(work, acme, run_id, plan, code_version="test", actor=ACTOR)
            await asyncio.sleep(0.01)
            await record(acme, EventKind.CAMPAIGN, "recorded after the as-of date", LATE)
            await runs.compute_run(work, storage, acme, run_id)
            return (
                await forecasting.read_corrections(storage, acme, run_id),
                await forecasting.read_profiles(storage, acme, run_id),
            )

    return asyncio.run(main())


def test_a_known_promotion_keeps_its_peak_and_a_later_event_or_an_error_is_capped(
    migrated: str, tenants: list[TenantContext]
) -> None:
    corrections, profiles = run_with(tenants, RUN_SETTINGS)
    found = peaks(corrections)

    assert found[PROMOTION] == ("event", "promotion", 200.0)
    assert found[LATE][0] == "outlier" and found[LATE][2] < 200  # recorded after the as-of date: unknown to the run
    assert found[ERROR][0] == "outlier" and found[ERROR][1] is None and found[ERROR][2] < 200
    assert profiles.column("event_peaks").to_pylist() == [1]
    assert profiles.column("outliers").to_pylist() == [2]


def test_respect_events_off_caps_the_promotion_too(migrated: str, tenants: list[TenantContext]) -> None:
    off = replace(RUN_SETTINGS, cleansing=forecasting.CleansingSettings(respect_events=False))
    corrections, profiles = run_with(tenants, off)

    assert pc.all(pc.equal(corrections.column("reason"), "outlier")).as_py()
    assert peaks(corrections)[PROMOTION][2] < 200
    assert profiles.column("event_peaks").to_pylist() == [0]
