"""A backtest of a demand snapshot, stored per run (issue #25), with the stockouts that an inventory snapshot finds
(issue #266), on a migrated throwaway database and the local
stack. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, timedelta
from functools import partial

import numpy as np
import pyarrow as pa
import pytest
from test_demand_snapshots import committed
from test_ingestion import new_tenant
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_master_data_commit import LAUNCHED
from test_master_data_commit import committed as committed_master_data
from test_series_profiles import (
    EMPTY,
    LAUNCH,
    NOT_YET,
    history_from,
    history_until,
    launch_data,
    master_data,
    run,
    same,
)

from horizon.core.lake import InvalidLakePath, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml import backtest
from horizon.ml.baselines import Forecast
from horizon.ml.metrics import Matrix
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.domain.runs import Stability
from horizon.modules.ingestion import api as ingestion

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

FIRST = date(2026, 1, 5)
WEEKS = 30
SETTINGS = forecasting.BacktestSettings(horizon=4, step=4, decision_lag=(2, 3), origins=3)
CUTS = (14, 18, 22, 26)  # three rolling origins and the holdout


def week(number: int) -> date:
    return FIRST + timedelta(days=7 * number)


def history(holdout: int = 10, until: int = WEEKS, low: Sequence[int] = ()) -> bytes:
    """A is 14 in one week of four, the last before every origin, so its mean beats its last value.
    B sells every third week; C starts in week 20. In the weeks of `low` A sells 2."""
    rows = ["sku,week,qty"]
    for number in range(until):
        usual = holdout if number >= 26 else 14 if number % 4 == 1 else 10
        rows.append(f"A,{week(number)},{2 if number in low else usual}")
        rows.append(f"B,{week(number)},{0 if number % 3 else 6}")
        if number >= 20:
            rows.append(f"C,{week(number)},7")
    return ("\n".join(rows) + "\n").encode()


RESUMED = {(14, 1), (18, 3), (22, 5), (26, 9)}  # cuts with one model of two written, by writes that succeeded


def inputs(snapshot_id: uuid.UUID) -> forecasting.BacktestInputs:
    no_events = forecasting.CleansingSettings(respect_events=False)  # without the run's calendar step (#231)
    return forecasting.BacktestInputs(
        snapshot_id, as_of=week(WEEKS), window=WEEKS, settings=SETTINGS, cleansing=no_events
    )


def mean(history: Matrix, *, horizon: int, season_length: int, quantiles: Sequence[float]) -> Forecast:
    point = np.repeat(np.nanmean(history, axis=1)[:, None], horizon, axis=1)
    return Forecast(point, np.repeat(point[:, :, None], len(quantiles), axis=2))


def lowest(errors: forecasting.RollingErrors) -> np.ndarray:
    return np.argmin(errors.absolute_error, axis=1)


async def everything(
    storage: ObjectStorage,
    tenant: TenantContext,
    run_id: uuid.UUID,
    shift: int = 0,
    models: Sequence[str] = ("seasonal_naive", "mean"),
) -> list[pa.Table]:
    """The table of every origin, with the rows of `models` one after the other, the selection and the scores."""
    origins = []
    for cut in CUTS:
        day = week(cut - shift)
        origins.append(
            pa.concat_tables([await forecasting.read_backtest(storage, tenant, run_id, day, name) for name in models])
        )
    selection = await forecasting.read_selection(storage, tenant, run_id)
    return [*origins, selection, await forecasting.read_backtest_scores(storage, tenant, run_id)]


def test_results_are_stored_per_series_model_origin_and_lag(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history())
        run_id = uuid.uuid4()
        await forecasting.backtest_series(
            work, storage, acme, run_id, inputs(snapshot.id), models={"mean": mean}, choose=lowest
        )
        *origins, selection, scores = await everything(storage, acme, run_id)

        for cut, table in zip(CUTS, origins, strict=True):
            names = ["A", "B"] if cut < 20 else ["A", "B", "C"]
            rows = table.to_pylist()
            assert [(r["model"], r["item_code"], r["lag"]) for r in rows] == [
                (model, item, lag) for model in ("seasonal_naive", "mean") for item in names for lag in (1, 2, 3, 4)
            ]
            assert {r["origin"] for r in rows} == {week(cut)} and all(r["scored"] for r in rows)
            assert [r["period_start"] for r in rows[:4]] == [week(cut + lag) for lag in range(4)]
        naive = origins[0].to_pylist()[0]  # A after 14 weeks: not a season yet, so the last value, 14
        assert (naive["forecast"], naive["recorded_quantity"], naive["location_code"]) == (14.0, 10.0, None)
        assert naive["p10"] <= naive["p50"] <= naive["p90"] and naive["mase_scale"] == pytest.approx(28 / 13)

        chosen = {r["item_code"]: r for r in selection.to_pylist()}
        assert [chosen[item]["model"] for item in "ABC"] == ["mean", "seasonal_naive", "seasonal_naive"]
        assert [chosen[item]["demand_class"] for item in "ABC"] == ["smooth", "intermittent", "smooth"]
        assert [chosen[item]["value_class"] for item in "ABC"] == ["A", "A", None]
        assert chosen["A"]["value_basis"] == "quantity"  # this file has no values
        assert chosen["A"]["scored_periods"] == 6  # lags 2 and 3 of three origins

        found = {(s["window"], s["model"], s["scope"], s["lag_first"], s["lag_last"]): s for s in scores.to_pylist()}
        assert {key[1] for key in found if key[0] == "rolling"} == {"seasonal_naive", "mean"}
        assert {key[1] for key in found if key[0] == "holdout"} == {"seasonal_naive", "mean", "chosen"}
        final = [r for r in origins[-1].to_pylist() if r["model"] == chosen[r["item_code"]]["model"]]
        error = sum(abs(r["forecast"] - r["recorded_quantity"]) for r in final if r["lag"] in (2, 3))
        demand = sum(r["recorded_quantity"] for r in final if r["lag"] in (2, 3))
        assert found["holdout", "chosen", "all", 2, 3]["wape"] == pytest.approx(error / demand)

    run(tenants, scenario)


@pytest.mark.parametrize("empty", [(), (25, 27)])
def test_another_holdout_changes_neither_the_choice_nor_what_led_to_it(
    migrated: str, tenants: list[TenantContext], empty: Sequence[int]
) -> None:
    """In week 25 A has no stock and sells 14, more than expected before the holdout. A holdout of 5000 raises the
    expected demand above it, which must not reach the origin that scores the week."""

    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        results, calibrations = [], []
        inventory = await committed_inventory(acme, balances(*[("A", week(n), 0) for n in empty])) if empty else None
        for body in (history(), history(holdout=5000)):
            snapshot, run_id = await committed(acme, body), uuid.uuid4()
            asked = replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id if inventory else None)
            await forecasting.backtest_series(work, storage, acme, run_id, asked, models={"mean": mean}, choose=lowest)
            results.append(await everything(storage, acme, run_id))
            calibrations.append(await forecasting.read_calibration(storage, acme, run_id))
        one, two = results
        assert [a.equals(b) for a, b in zip(one, two, strict=True)] == [True, True, True, False, True, False]
        outcome = ["recorded_quantity", "scored"]
        assert one[3].drop_columns(outcome).equals(two[3].drop_columns(outcome))
        assert same(*calibrations)

    run(tenants, scenario)


@pytest.mark.parametrize(("writes", "low"), [*((n, ()) for n in range(11)), *((n, (19, 27)) for n in (3, 5, 9))])
def test_a_retry_finishes_what_is_missing_with_the_choice_already_made(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch, writes: int, low: Sequence[int]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history(low=low))
        whole, broken = uuid.uuid4(), uuid.uuid4()
        asked = inputs(snapshot.id)
        if low:  # with stockouts found in a rolling window and in the holdout
            inventory = await committed_inventory(acme, balances(*[("A", week(n), 0) for n in low]))
            asked = replace(asked, inventory_snapshot_id=inventory.id)
        await forecasting.backtest_series(work, storage, acme, whole, asked, models={"mean": mean}, choose=lowest)

        real_write, real_forecast, done = TenantLake.write_table, backtest.forecast_origin, []
        chosen_times, forecast_cuts = [], []

        async def fails_after(lake: TenantLake, prefix: object, table: pa.Table) -> list[str]:
            if not {"last_day_sold", "launch_date"} & set(
                table.column_names
            ):  # with inventory, the sales dates come first
                if len(done) == writes:
                    raise ConnectionError
                done.append(prefix)
            return await real_write(lake, prefix, table)  # type: ignore[arg-type]

        with monkeypatch.context() as patch:
            patch.setattr(TenantLake, "write_table", fails_after)
            with pytest.raises(ConnectionError):
                await forecasting.backtest_series(
                    work, storage, acme, broken, asked, models={"mean": mean}, choose=lowest
                )

        def counted(panel: object, cut: int, settings: object, models: dict[str, object], *rest: object) -> object:
            forecast_cuts.append(cut)
            # A model whose table is there is not computed again.
            assert list(models) == (["mean"] if (cut, writes) in RESUMED else ["seasonal_naive", "mean"])
            return real_forecast(panel, cut, settings, models, *rest)  # type: ignore[arg-type]

        real_check = backtest.check_choice
        with monkeypatch.context() as patch:
            patch.setattr(backtest, "forecast_origin", counted)
            patch.setattr(backtest, "check_choice", lambda *args: chosen_times.append(1) or real_check(*args))
            for _ in range(2):  # the second one finds nothing to do
                await forecasting.backtest_series(
                    work, storage, acme, broken, asked, models={"mean": mean}, choose=lowest
                )
        # Writes: two models at three rolling origins, the selection, the calibration, two models at the holdout,
        # the scores.
        assert forecast_cuts == [*CUTS[min(writes // 2, 3) : 3], *([26] if writes < 10 else [])]
        assert len(chosen_times) == 1
        for one, two in zip(
            await everything(storage, acme, whole), await everything(storage, acme, broken), strict=True
        ):
            assert one.equals(two)

    run(tenants, scenario)


def test_the_choice_is_stored_before_the_holdout_is_forecast(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot, run_id = await committed(acme, history()), uuid.uuid4()
        real = backtest.forecast_origin

        def stops_at_the_holdout(panel: object, cut: int, *rest: object) -> backtest.Origin:
            if cut == 26:
                raise ConnectionError
            return real(panel, cut, *rest)  # type: ignore[arg-type]

        monkeypatch.setattr(backtest, "forecast_origin", stops_at_the_holdout)
        with pytest.raises(ConnectionError):
            await forecasting.backtest_series(work, storage, acme, run_id, inputs(snapshot.id))
        assert (await forecasting.read_selection(storage, acme, run_id)).num_rows == 3

    run(tenants, scenario)


def test_other_inputs_for_the_same_run_are_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot, run_id = await committed(acme, history()), uuid.uuid4()
        asked = inputs(snapshot.id)
        await forecasting.backtest_series(work, storage, acme, run_id, asked)
        with pytest.raises(forecasting.RunInputsChanged):
            await forecasting.backtest_series(work, storage, acme, run_id, asked, models={"mean": mean})
        with pytest.raises(forecasting.RunInputsChanged):
            await forecasting.backtest_series(work, storage, acme, run_id, asked, choose=lowest)
        with pytest.raises(forecasting.RunInputsChanged):
            other = replace(asked, settings=replace(SETTINGS, decision_lag=(1, 1)))
            await forecasting.backtest_series(work, storage, acme, run_id, other)
        for unnamed in (partial(lowest), lambda errors: lowest(errors)):
            with pytest.raises(ValueError, match="function of a module"):
                await forecasting.backtest_series(work, storage, acme, uuid.uuid4(), asked, choose=unnamed)
        with pytest.raises(ValueError, match="periods"):
            await forecasting.backtest_series(work, storage, acme, uuid.uuid4(), replace(asked, window=16))

    run(tenants, scenario)


def test_a_short_history_has_no_rows_at_the_origins_before_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot, run_id = await committed(acme, history(until=3)), uuid.uuid4()
        await forecasting.backtest_series(work, storage, acme, run_id, replace(inputs(snapshot.id), as_of=week(3)))
        *origins, selection, scores = await everything(storage, acme, run_id, WEEKS - 3, ["seasonal_naive"])
        assert [table.num_rows for table in origins] == [0, 0, 0, 0]  # the holdout is longer than the history
        assert selection["model"].to_pylist() == ["seasonal_naive"] * 2
        assert set(scores["scored_periods"].to_pylist()) == {0}

    run(tenants, scenario)


def test_another_tenant_reads_and_backtests_nothing_of_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        globex = await new_tenant(tenants, "globex")
        snapshot, run_id = await committed(acme, history()), uuid.uuid4()
        await forecasting.backtest_series(work, storage, acme, run_id, inputs(snapshot.id))
        for read in (forecasting.read_selection, forecasting.read_backtest_scores):
            with pytest.raises(InvalidLakePath, match="no finished table"):
                await read(storage, globex, run_id)
        with pytest.raises(InvalidLakePath, match="no finished table"):
            await forecasting.read_backtest(storage, globex, run_id, week(26), "seasonal_naive")
        with pytest.raises(ingestion.SnapshotNotFound):
            await forecasting.backtest_series(work, storage, globex, run_id, inputs(snapshot.id))

    run(tenants, scenario)


def test_inventory_stockouts_are_not_scored_and_do_not_calibrate(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history(low=(19, 27)))
        inventory = await committed_inventory(acme, balances(("A", week(19), 0), ("A", week(27), 0)))
        alone, given = uuid.uuid4(), uuid.uuid4()
        for run_id, found in ((alone, None), (given, inventory.id)):
            asked = replace(inputs(snapshot.id), inventory_snapshot_id=found)
            await forecasting.backtest_series(work, storage, acme, run_id, asked, models={"mean": mean}, choose=lowest)

        before, after = await everything(storage, acme, alone), await everything(storage, acme, given)
        for table in before[:4]:
            assert all(table["scored"].to_pylist())
        for table, origin in zip(after[:4], CUTS, strict=True):
            unscored = {(r["item_code"], r["period_start"]) for r in table.to_pylist() if not r["scored"]}
            assert unscored == {18: {("A", week(19))}, 26: {("A", week(27))}}.get(origin, set())
            assert None not in table["recorded_quantity"].to_pylist()  # what was sold is still there

        periods = [{r["item_code"]: r["scored_periods"] for r in tables[4].to_pylist()} for tables in (before, after)]
        assert periods[0]["A"] == 6 and periods[1]["A"] == 5 and periods[0]["B"] == periods[1]["B"]
        cells = []
        for run_id in (alone, given):
            rows = (await forecasting.read_calibration(storage, acme, run_id)).to_pylist()
            each = [r for r in rows if r["model"] == "mean" and r["quantile"] == 0.5]
            cells.append([sum(r["cells"] for r in each if r["lag"] == lag) for lag in (1, 2, 3, 4)])
        assert [one - two for one, two in zip(*cells, strict=True)] == [0, 1, 0, 0]  # week 19, two weeks after week 17

        # At the next origin the week without stock is trained on as its expected demand.
        trained = [
            next(r["forecast"] for r in tables[2].to_pylist() if r["model"] == "mean" and r["item_code"] == "A")
            for tables in (before, after)
        ]
        assert trained[1] > trained[0] and trained[1] > 10.5

    run(tenants, scenario)


def test_the_classes_of_the_scores_use_the_found_stockouts(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history())
        empty = [("B", week(n), 0) for n in range(26) if n % 3]  # every week in which B sells nothing
        inventory = await committed_inventory(acme, balances(*empty))
        classes = []
        for found in (None, inventory.id):
            run_id, asked = uuid.uuid4(), replace(inputs(snapshot.id), inventory_snapshot_id=found)
            await forecasting.backtest_series(work, storage, acme, run_id, asked)
            rows = (await forecasting.read_selection(storage, acme, run_id)).to_pylist()
            classes.append({r["item_code"]: r["demand_class"] for r in rows}["B"])
        assert classes[0] == "intermittent" and classes[1] != "intermittent"

    run(tenants, scenario)


def test_later_balances_change_no_earlier_origin(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history(low=(19, 23, 27)))
        known = await committed_inventory(acme, balances(("A", week(19), 0)))
        later = await committed_inventory(acme, balances(*[("A", week(n), 0) for n in (23, 27, WEEKS)]))
        assert later.rows > known.rows
        results = []
        for inventory in (known, later):
            run_id, asked = uuid.uuid4(), replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
            await forecasting.backtest_series(work, storage, acme, run_id, asked, models={"mean": mean}, choose=lowest)
            results.append(await everything(storage, acme, run_id))
        one, two = results
        assert [same(a, b) for a, b in zip(one[:4], two[:4], strict=True)] == [True, True, False, False]
        # Week 23 is after the third origin: it is no longer scored there, and the forecasts are the same.
        assert same(one[2].drop_columns(["scored"]), two[2].drop_columns(["scored"]))
        assert not one[3]["forecast"].equals(two[3]["forecast"])  # it is before the holdout's

    run(tenants, scenario)


def test_a_discontinued_item_is_scored_on_its_recorded_demand(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history_until())
        inventory = await committed_inventory(acme, balances(*EMPTY))
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
        results = []
        for status in ("active", "discontinued"):
            await committed_master_data(acme, master_data(status))
            run_id = uuid.uuid4()
            await forecasting.backtest_series(work, storage, acme, run_id, asked, models={"mean": mean}, choose=lowest)
            results.append(await everything(storage, acme, run_id))
        active, gone = ([[r for r in table.to_pylist() if r["item_code"] == "A"] for table in t[:4]] for t in results)
        assert active[:2] == gone[:2]  # weeks 14 to 21 are before the end
        assert [any(r["scored"] for r in rows) for rows in active] == [True, True, False, False]
        assert all(r["scored"] for rows in gone for r in rows)
        last = [next(r["forecast"] for r in rows if r["model"] == "mean") for rows in (active[3], gone[3])]
        assert last[1] < last[0]  # weeks 22 to 25 are trained on as the zeros they were

    run(tenants, scenario)


def test_the_backtest_leaves_the_time_before_a_launch_as_recorded(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history_from())
        inventory = await committed_inventory(acme, balances(*NOT_YET))
        results = []
        for launch, found in ((None, inventory.id), (week(LAUNCH), inventory.id), (None, None)):
            await committed_master_data(acme, launch_data(launch), LAUNCHED)
            run_id, asked = uuid.uuid4(), replace(inputs(snapshot.id), inventory_snapshot_id=found)
            await forecasting.backtest_series(work, storage, acme, run_id, asked, models={"mean": mean}, choose=lowest)
            results.append(await everything(storage, acme, run_id))
        unknown, dated, without = results
        assert all(same(one, two) for one, two in zip(dated, without, strict=True))  # no stockout anywhere
        means = [
            [r["forecast"] for r in table.to_pylist() if (r["item_code"], r["model"]) == ("A", "mean")]
            for table in (unknown[0], dated[0])
        ]
        assert max(means[1]) < 10 <= min(means[0])  # trained on the zeros, and on the level of after the launch

    run(tenants, scenario)


def test_the_backtest_reads_the_items_that_profiling_recorded(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history_until())
        inventory = await committed_inventory(acme, balances(*EMPTY))
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
        profiling = forecasting.ProfilingInputs(
            snapshot.id, asked.as_of, asked.window, asked.cleansing, inventory_snapshot_id=inventory.id
        )
        await committed_master_data(acme, master_data("discontinued"))
        run_id = uuid.uuid4()
        await forecasting.profile_series(work, storage, acme, run_id, profiling)
        await committed_master_data(acme, master_data("active"))  # sold again, after the run read it
        await forecasting.backtest_series(work, storage, acme, run_id, asked)
        rows = (await forecasting.read_backtest(storage, acme, run_id, week(26), "seasonal_naive")).to_pylist()
        assert all(row["scored"] for row in rows)  # with A on sale, its weeks without stock are not

    run(tenants, scenario)


def test_the_end_of_sales_deduced_for_the_rolling_origins_ignores_the_holdout(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        await committed_master_data(acme, master_data("discontinued"))
        results, calibrations = [], []
        for back in (False, True):  # in the holdout A stays without stock, or has some again and sells
            sales = history_until().decode().splitlines()
            if back:
                sales = [
                    f"{row[:-2]},10" if row.startswith("A,") and row[2:12] >= str(week(26)) else row for row in sales
                ]
            snapshot = await committed(acme, ("\n".join(sales) + "\n").encode())
            stock = [(item, day, 10 if back and day >= week(26) else 0) for item, day, _ in EMPTY]
            inventory = await committed_inventory(acme, balances(*stock))
            run_id, asked = uuid.uuid4(), replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
            await forecasting.backtest_series(work, storage, acme, run_id, asked, models={"mean": mean}, choose=lowest)
            results.append(await everything(storage, acme, run_id))
            calibrations.append(await forecasting.read_calibration(storage, acme, run_id))
        one, two = results
        assert [same(a, b) for a, b in zip(one, two, strict=True)] == [True, True, True, False, True, False]
        assert same(*calibrations)

    run(tenants, scenario)


def test_without_inventory_results_are_unchanged(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history(low=(19,)))
        elsewhere = await committed_inventory(acme, balances(("Z", week(19), 0)))  # an item with no demand here
        alone, other = uuid.uuid4(), uuid.uuid4()
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=elsewhere.id)
        await forecasting.backtest_series(work, storage, acme, alone, inputs(snapshot.id), models={"mean": mean})
        await forecasting.backtest_series(work, storage, acme, other, asked, models={"mean": mean})
        for one, two in zip(
            await everything(storage, acme, alone), await everything(storage, acme, other), strict=True
        ):
            assert same(one, two)
        calibrations = [await forecasting.read_calibration(storage, acme, run_id) for run_id in (alone, other)]
        assert same(*calibrations)

        # A run without inventory has the inputs it had before inventory could be given.
        assert b"inventory" not in inputs(snapshot.id).as_json(["mean"], lowest)
        with pytest.raises(forecasting.RunInputsChanged):
            await forecasting.backtest_series(work, storage, acme, alone, asked, models={"mean": mean})

    run(tenants, scenario)


def test_the_inventory_of_another_tenant_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        globex = await new_tenant(tenants, "globex")
        snapshot = await committed(acme, history())
        theirs = await committed_inventory(globex, balances(("A", week(19), 0)))
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=theirs.id)
        with pytest.raises(ingestion.SnapshotNotFound):
            await forecasting.backtest_series(work, storage, acme, uuid.uuid4(), asked)

    run(tenants, scenario)


def test_the_challengers_compete_and_the_choice_is_scored_on_the_holdout(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history())
        run_id = uuid.uuid4()
        await forecasting.backtest_series(
            work,
            storage,
            acme,
            run_id,
            inputs(snapshot.id),
            models={n: model for n, model in forecasting.CHALLENGERS.items() if n != "lgbm"},  # test_global_model_runs
            choose=forecasting.choose_lowest_error,
        )
        names = (
            "seasonal_naive",
            "ets",
            "tsb",
            "croston",
            "sba",
            "adida",
            "theta",
            "naive",
            "drift",
            "mean",
            "window_mean",
        )
        *origins, selection, scores = await everything(storage, acme, run_id, models=names)

        for table in origins:
            rows = table.to_pylist()
            assert {r["model"] for r in rows} == set(names)
            assert all(r["forecast"] >= 0 and r["p10"] <= r["p50"] <= r["p90"] for r in rows)
        chosen = {r["item_code"]: r["model"] for r in selection.to_pylist()}
        assert set(chosen) == {"A", "B", "C"} and set(chosen.values()) <= set(names)
        windows = {(s["window"], s["model"]) for s in scores.to_pylist()}
        assert {("holdout", "chosen"), *(("rolling", name) for name in names)} <= windows

    run(tenants, scenario)


def all_mean(errors: forecasting.RollingErrors) -> Matrix:
    weights = np.zeros_like(errors.absolute_error)
    weights[:, errors.models.index("mean")] = 1
    return weights


def test_another_holdout_does_not_change_which_models_are_kept(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        before, results = uuid.uuid4(), []
        first = inputs((await committed(acme, history())).id)
        await forecasting.backtest_series(work, storage, acme, before, first, models={"mean": mean}, weigh=all_mean)
        for body in (history(), history(holdout=5000)):
            run_id = uuid.uuid4()
            asked = replace(inputs((await committed(acme, body)).id), stability=Stability(before))
            await forecasting.backtest_series(
                work, storage, acme, run_id, asked, models={"mean": mean}, weigh=forecasting.choose_top_k
            )
            results.append(await forecasting.read_selection(storage, acme, run_id))
        one, two = results
        assert one.equals(two)
        # A is better with its mean, which it keeps. The mean of B and C is worse than their last value by far more.
        decided = {row["item_code"]: (row["model"], row["decided_by"]) for row in one.to_pylist()}
        assert decided["A"] == ("mean", "kept") and "rule" in {how for _, how in decided.values()}

    run(tenants, scenario)


def test_the_kept_weights_are_those_the_average_is_judged_and_calibrated_with(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        before, run_id = uuid.uuid4(), uuid.uuid4()
        first = inputs((await committed(acme, history())).id)
        await forecasting.backtest_series(work, storage, acme, before, first, models={"mean": mean}, weigh=all_mean)
        asked = replace(first, stability=Stability(before, 0.99))  # hardly anything is that much better
        await forecasting.backtest_series(
            work, storage, acme, run_id, asked, models={"mean": mean}, weigh=forecasting.choose_top_k
        )
        selection = await forecasting.read_selection(storage, acme, run_id)
        assert set(selection.column("model").to_pylist()) == {"mean"}
        old = await forecasting.read_selection(storage, acme, before)
        assert selection.column("absolute_error").equals(old.column("absolute_error"))
        shifts: dict[str, list[tuple[object, ...]]] = {}
        for row in (await forecasting.read_calibration(storage, acme, run_id)).to_pylist():
            shifts.setdefault(row.pop("model"), []).append(tuple(row.values()))
        assert shifts["chosen"] == shifts["mean"]

    run(tenants, scenario)


def test_a_run_is_compared_with_one_of_the_rule_before_or_of_models_it_has_no_more(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        older, gone, one, two = [uuid.uuid4() for _ in range(4)]
        first = inputs((await committed(acme, history())).id)
        await forecasting.backtest_series(work, storage, acme, older, first, models={"mean": mean}, choose=lowest)
        await forecasting.backtest_series(work, storage, acme, gone, first, models={"mean": mean}, weigh=all_mean)

        # One model per series counts as all of its weight.
        asked = replace(first, stability=Stability(older, 0.99))
        rule = forecasting.choose_top_k
        await forecasting.backtest_series(work, storage, acme, one, asked, models={"mean": mean}, weigh=rule)
        before = await forecasting.read_selection(storage, acme, older)
        kept = await forecasting.read_selection(storage, acme, one)
        assert kept.column("model").equals(before.column("model"))
        assert "kept" in kept.column("decided_by").to_pylist()

        asked = replace(first, stability=Stability(gone, 0.99))
        await forecasting.backtest_series(work, storage, acme, two, asked, weigh=rule)
        free = (await forecasting.read_selection(storage, acme, two)).to_pylist()
        assert {(row["model"], row["decided_by"]) for row in free} == {("seasonal_naive", "rule")}

    run(tenants, scenario)
