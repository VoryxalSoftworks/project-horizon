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
from horizon.ml.backtest import RollingErrors, Scopes
from horizon.ml.selection import choose_top_k
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.application.run_tables import read_run_table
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
NAMES = ("seasonal_naive", *MODELS)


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
                *[
                    pa.concat_tables(
                        [await forecasting.read_backtest(storage, acme, run_id, week(cut), name) for name in NAMES]
                    )
                    for cut in CUTS
                ],
                *rolling,
                await forecasting.read_calibration(storage, acme, run_id),
                await forecasting.read_selection(storage, acme, run_id),
                await forecasting.read_backtest_scores(storage, acme, run_id),
                await forecasting.read_forecast(storage, acme, run_id),
                await read_run_table(storage, acme, run_id, "rolling_errors"),
                await forecasting.read_forecast_errors(storage, acme, run_id),
            )

    *stored, calibration, selection, scores, forecast, rolling, final = asyncio.run(main())

    every, origins = stored[: len(CUTS)], stored[len(CUTS) :]
    assert [table.num_rows for table in origins] == [ITEMS * RUN_SETTINGS.backtest.horizon] * len(CUTS)
    models = set(calibration.column("model").to_pylist())
    assert models == {*NAMES, "chosen"}
    assert calibration.num_rows == len(models) * 5 * RUN_SETTINGS.backtest.horizon * 3  # classes × lags × quantiles
    assert any(row["shift"] != 0 for row in calibration.to_pylist())

    holdout = [row for row in scores.to_pylist() if row["window"] == "holdout" and row["scope"] == "all"]
    assert {row["model"] for row in holdout} == models
    assert all(row["coverage"] is not None and row["pinball"] is not None for row in holdout)
    assert all(row["coverage"] is None for row in scores.to_pylist() if row["window"] == "rolling")

    chosen = selection.column("model").to_pylist()
    assert (
        sum("lgbm" in name.split("+") for name in chosen) > ITEMS / 2
    )  # only the calendar shows when the promotions come

    rows = [row for row in forecast.to_pylist() if "lgbm" in row["model"].split("+")]
    assert all(0 <= row["p10"] <= row["p50"] <= row["p90"] for row in rows)
    promoted = week(next(number for number in PROMOTED if number >= WEEKS))
    during = np.mean([row["forecast"] for row in rows if row["period_start"] == promoted])
    before = np.mean([row["forecast"] for row in rows if row["period_start"] == promoted - timedelta(days=7)])
    assert during > 2 * before

    in_scales, in_units = [np.array(table.column("errors").to_pylist()) for table in (rolling, final)]
    # The same errors, at the level each series has now.
    np.testing.assert_allclose(in_units, in_scales * (in_units[:, :1] / in_scales[:, :1]), rtol=1e-3, atol=1e-3)
    assert (in_units[:, 0] / in_scales[:, 0] > 0).all()
    check_the_averages_calibration(every[:-1], calibration, selection, in_scales)  # without the holdout


def check_the_averages_calibration(
    every: list[pa.Table], calibration: pa.Table, selection: pa.Table, stored: np.ndarray
) -> None:
    """The shifts and the errors of the average, worked out again from the stored origins: those of an origin come from
    weights learned without it."""
    horizon, (first, last) = RUN_SETTINGS.backtest.horizon, RUN_SETTINGS.backtest.decision_lag
    lags = slice(first - 1, last)

    def column(table: pa.Table, name: str) -> np.ndarray:  # (model, series, lag)
        return table.column(name).to_numpy(zero_copy_only=False).astype(float).reshape(len(NAMES), ITEMS, horizon)

    recorded = [column(table, "recorded_quantity")[0] for table in every]
    errors = [
        np.abs(column(table, "forecast") - actual)[..., lags].sum(axis=2).T
        for table, actual in zip(every, recorded, strict=True)
    ]
    scopes = Scopes(np.zeros(ITEMS, dtype=np.int8), np.zeros(ITEMS, dtype=bool))  # not used: every period is scored
    residuals, missed, by_series = [], np.zeros(ITEMS), []
    for number, table in enumerate(every):
        apart = [k for k in range(len(every)) if k != number and abs(CUTS[k] - CUTS[number]) >= horizon]
        others = apart or [k for k in range(len(every)) if k != number]
        scored = np.full(ITEMS, len(others) * (last - first + 1))
        seen = RollingErrors(NAMES, sum(errors[k] for k in others), scored, scored, scopes, int(scored[0]))
        weights = choose_top_k(seen).T[:, :, None]
        point = (weights * column(table, "forecast")).sum(axis=0)
        missed += np.abs(point - recorded[number])[:, lags].sum(axis=1)
        by_series.append((recorded[number] - point) / column(table, "mase_scale")[0])
        low = (weights * column(table, "p10")).sum(axis=0)
        residuals.append((recorded[number] - low) / column(table, "mase_scale")[0])
    np.testing.assert_allclose(selection.column("absolute_error").to_numpy(), missed)
    np.testing.assert_allclose(stored, np.concatenate(by_series, axis=1), rtol=1e-4, atol=1e-4)  # in 32 bits
    expected = np.quantile(np.concatenate(residuals), 0.1, axis=0, method="inverted_cdf")
    shifts = [
        row["shift"]
        for row in calibration.to_pylist()
        if (row["model"], row["demand_class"], row["quantile"]) == ("chosen", "smooth", 0.1)
    ]
    np.testing.assert_allclose(shifts, expected)
