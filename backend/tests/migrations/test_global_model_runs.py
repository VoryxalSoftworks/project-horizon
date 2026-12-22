"""The global LightGBM model and calibrated quantiles through a whole run (#27): the calendar step, profiling,
the backtest with its calibration, and the forecast. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import timedelta

import numpy as np
import pyarrow as pa
import pytest
from test_backtest_runs import CUTS, WEEKS, week
from test_demand_snapshots import committed
from test_event_peaks import record
from test_forecast_runs import ACTOR, HORIZON, RUN_SETTINGS, manifest
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import WORKER
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.domain.events import EventKind

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ITEMS = 80  # enough residuals at each lag for a shift of their own (horizon.ml.calibration.MIN_CELLS)
PROMOTED = tuple(range(2, WEEKS + HORIZON, 5))  # weeks of a promotion: every item sells three times more


def history() -> bytes:
    rng = np.random.default_rng(7)
    rows = ["sku,week,qty"]
    for item in range(ITEMS):
        level = rng.uniform(10, 60)
        for number in range(WEEKS):
            quantity = level * (3 if number in PROMOTED else 1) * rng.uniform(0.8, 1.2)
            rows.append(f"S{item:03d},{week(number)},{quantity:.1f}")
    return ("\n".join(rows) + "\n").encode()


# The other challengers are in test_backtest_runs; fewer models keep this run short.
MODELS = ("ets", "tsb", "lgbm")


def test_the_global_model_competes_and_its_quantiles_are_calibrated_on_the_rolling_origins(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def main() -> tuple[pa.Table, ...]:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        for number in PROMOTED:  # all known before the as-of date, the forecast's weeks too
            await record(acme, EventKind.PROMOTION, f"Promotion {number}", number, recorded_on=week(0))
        plan = forecasting.RunManifest(
            "default",
            snapshot.id,
            manifest(snapshot.id).as_of,
            HORIZON,
            replace(RUN_SETTINGS, challengers=MODELS).configuration(),
        )
        async with runtime(WORKER) as (work, storage):
            run_id = uuid.uuid4()
            await runs.register_run(work, acme, run_id, plan, code_version="test", actor=ACTOR)
            await runs.compute_run(work, storage, acme, run_id)
            rolling = [await forecasting.read_backtest(storage, acme, run_id, week(cut), "lgbm") for cut in CUTS]
            return (
                *rolling,
                await forecasting.read_calibration(storage, acme, run_id),
                await forecasting.read_selection(storage, acme, run_id),
                await forecasting.read_backtest_scores(storage, acme, run_id),
                await forecasting.read_forecast(storage, acme, run_id),
            )

    *origins, calibration, selection, scores, forecast = asyncio.run(main())

    assert [table.num_rows for table in origins] == [ITEMS * RUN_SETTINGS.backtest.horizon] * len(CUTS)
    models = set(calibration.column("model").to_pylist())
    assert models == {"seasonal_naive", *MODELS}
    assert calibration.num_rows == len(models) * 5 * RUN_SETTINGS.backtest.horizon * 3  # classes × lags × quantiles
    assert any(row["shift"] != 0 for row in calibration.to_pylist())

    holdout = [row for row in scores.to_pylist() if row["window"] == "holdout" and row["scope"] == "all"]
    assert {row["model"] for row in holdout} == models | {"chosen"}
    assert all(row["coverage"] is not None and row["pinball"] is not None for row in holdout)
    assert all(row["coverage"] is None for row in scores.to_pylist() if row["window"] == "rolling")

    chosen = selection.column("model").to_pylist()
    assert chosen.count("lgbm") > ITEMS / 2  # only the calendar shows when the promotions come

    rows = [row for row in forecast.to_pylist() if row["model"] == "lgbm"]
    assert all(0 <= row["p10"] <= row["p50"] <= row["p90"] for row in rows)
    promoted = week(next(number for number in PROMOTED if number >= WEEKS))
    during = np.mean([row["forecast"] for row in rows if row["period_start"] == promoted])
    before = np.mean([row["forecast"] for row in rows if row["period_start"] == promoted - timedelta(days=7)])
    assert during > 2 * before
