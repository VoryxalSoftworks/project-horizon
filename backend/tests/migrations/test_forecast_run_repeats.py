"""A forecast run made again, or going on after a stop, gives the same results. Apart from test_forecast_runs.py so that
neither file holds up its part of the suite (issue #503)."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from typing import Any

import pytest
from test_backtest_runs import WEEKS, history, week
from test_demand_snapshots import committed
from test_forecast_runs import (
    ACTOR,
    EVERY_MODEL,
    RUN_SETTINGS,
    compared,
    manifest,
    produced,
    released,
    scenario_with,
    weights_by_item,
    with_inventory,
)
from test_ingestion import new_tenant
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_series_profiles import EMPTY, history_until

from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.application.run_tables import RunTables, read_run_table
from horizon.modules.forecasting.domain.runs import Pin

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


def test_the_same_manifest_gives_the_same_results(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        plan = manifest(snapshot.id, settings=EVERY_MODEL)
        one, _ = await produced(work, storage, acme, plan)
        two, _ = await produced(work, storage, acme, plan)

        first = await forecasting.read_forecast(storage, acme, one)
        assert first.equals(await forecasting.read_forecast(storage, acme, two))
        lake = TenantLake(storage, acme)
        listed = [
            json.loads(await lake.read_file(lake.layout.forecast_run(run), forecasting.OUTPUT_MANIFEST))
            for run in (one, two)
        ]
        assert listed[0]["tables"] == listed[1]["tables"]  # every part of every table, byte for byte

        rows = (await forecasting.read_forecast(storage, acme, one)).to_pylist()
        assert [(r["item_code"], r["lag"]) for r in rows] == [(item, lag) for item in "ABC" for lag in range(1, 7)]
        assert rows[0]["period_start"] == week(WEEKS) and rows[5]["period_start"] == week(WEEKS + 5)
        selection = {
            r["item_code"]: r["model"] for r in (await forecasting.read_selection(storage, acme, one)).to_pylist()
        }
        assert {r["item_code"]: r["model"] for r in rows} == selection
        assert all(0 <= r["p10"] <= r["p50"] <= r["p90"] for r in rows)
        assert {t["name"] for t in listed[0]["tables"]} >= {"profiles", "selection", "backtest_scores", "forecast"}

    scenario_with(tenants, scenario)


def test_a_run_registered_with_the_rule_before_keeps_its_results(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        plan = manifest(snapshot.id, settings=replace(EVERY_MODEL, rule="horizon.ml.backtest.choose_lowest_error"))
        run_id = uuid.uuid4()
        await runs.register_run(work, acme, run_id, plan, code_version="test", actor=ACTOR)
        tables = await runs.compute_run(work, storage, acme, run_id)
        assert not {"selection_weights", "rolling_errors", "forecast_errors"} & set(tables)
        assert not any("model=chosen" in name for name in tables)
        selection = (await forecasting.read_selection(storage, acme, run_id)).to_pylist()
        assert all("+" not in row["model"] for row in selection)
        models = {row["model"] for row in (await forecasting.read_calibration(storage, acme, run_id)).to_pylist()}
        assert "chosen" not in models
        rows = (await forecasting.read_forecast(storage, acme, run_id)).to_pylist()
        assert {r["item_code"]: r["model"] for r in rows} == {r["item_code"]: r["model"] for r in selection}

    scenario_with(tenants, scenario)


def test_a_repeated_run_compares_with_the_run_of_its_manifest(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        # The first run has one model only, and the second more, which are better for some series.
        few = replace(EVERY_MODEL, challengers=("naive",))
        first = await released(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS - 1), settings=few))
        plan = compared(manifest(snapshot.id, settings=EVERY_MODEL), first)
        one, _ = await produced(work, storage, acme, plan)
        alone, _ = await produced(work, storage, acme, manifest(snapshot.id, settings=EVERY_MODEL))
        # A later publication changes nothing: the manifest names the run.
        await released(work, storage, acme, manifest(snapshot.id, settings=few))
        two, _ = await produced(work, storage, acme, plan)
        lake = TenantLake(storage, acme)
        listed = [
            json.loads(await lake.read_file(lake.layout.forecast_run(run), forecasting.OUTPUT_MANIFEST))["tables"]
            for run in (one, two)
        ]
        assert listed[0] == listed[1]

        rows = (await forecasting.read_selection(storage, acme, one)).to_pylist()
        decided = {row["item_code"]: row["decided_by"] for row in rows}
        before, free, now = [await weights_by_item(storage, acme, run) for run in (first, alone, one)]
        assert set(decided.values()) <= {"kept", "rule"} and "kept" in decided.values()
        assert now == {item: before[item] if how == "kept" else free[item] for item, how in decided.items()}
        assert "decided_by" not in (await forecasting.read_selection(storage, acme, alone)).column_names

    scenario_with(tenants, scenario)


def test_a_run_of_another_scope_or_tenant_is_not_compared_with(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        globex = await new_tenant(tenants, "globex")
        theirs = await released(work, storage, globex, manifest((await committed(globex, history())).id))
        elsewhere = await released(work, storage, acme, manifest(snapshot.id, scope="other"))
        later = await released(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS + 1)))
        running = uuid.uuid4()
        await runs.register_run(work, acme, running, manifest(snapshot.id), code_version="test", actor=ACTOR)
        for previous in (theirs, elsewhere, later, running, uuid.uuid4()):
            with pytest.raises(forecasting.RunInputsChanged):
                plan = compared(manifest(snapshot.id), previous)
                await runs.register_run(work, acme, uuid.uuid4(), plan, code_version="test", actor=ACTOR)

    scenario_with(tenants, scenario)


STEPS = ("selection", "rolling_errors", "calibration", "model=chosen", "backtest_scores", "forecast_errors", "forecast")


@pytest.mark.parametrize(("table", "held"), [*((step, False) for step in STEPS), *((step, True) for step in STEPS[:4])])
def test_a_run_stopped_between_two_tables_gives_the_same(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch, table: str, held: bool
) -> None:
    """The members' quantiles are stored shifted, and the average needs them as they were: a retry makes them again."""

    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        plan = manifest(snapshot.id)
        if held:  # with a pinned model, and the models of the week before to keep
            first = await released(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS - 1)))
            pinned = replace(RUN_SETTINGS, pins=(Pin(model="seasonal_naive", item_code="A"),))
            plan = compared(manifest(snapshot.id, settings=pinned), first)
        whole, _ = await produced(work, storage, acme, plan)
        write = RunTables.write

        async def stops(tables: RunTables, name: str, rows: Any) -> None:  # noqa: ANN401
            if name.endswith(table):
                raise ConnectionError(name)
            await write(tables, name, rows)

        run_id = uuid.uuid4()
        await runs.register_run(work, acme, run_id, plan, code_version="test", actor=ACTOR)
        with monkeypatch.context() as patched:
            patched.setattr(RunTables, "write", stops)
            with pytest.raises(ConnectionError, match=table):
                await runs.compute_run(work, storage, acme, run_id)
        names = await runs.compute_run(work, storage, acme, run_id)
        await runs.verify_run(storage, acme, run_id, names)
        for name in names:
            one, two = [await read_run_table(storage, acme, made, name) for made in (whole, run_id)]
            assert one.equals(two), name

    scenario_with(tenants, scenario)


def test_the_same_manifest_with_inventory_gives_the_same_results(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, _: Any) -> None:
        snapshot = await committed(acme, history_until())
        inventory = await committed_inventory(acme, balances(*EMPTY))
        plan = with_inventory(snapshot.id, inventory.id)
        one, two = [(await produced(work, storage, acme, plan))[0] for _ in range(2)]
        for name in (
            "items_not_sold",
            "item_launches",
            "profiles",
            "corrections",
            "selection",
            "backtest_scores",
            "forecast",
        ):
            first, second = [await read_run_table(storage, acme, run_id, name) for run_id in (one, two)]
            assert first.equals(second), name

    scenario_with(tenants, scenario)
