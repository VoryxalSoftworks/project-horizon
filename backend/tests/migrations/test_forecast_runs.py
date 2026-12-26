"""Forecast runs and their publication (issue #101), on a migrated throwaway database and the local stack: the
manifest, verified immutable outputs, completion and its outbox event in one transaction, the published pointer,
retries, cancellation and tenant isolation. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.worker import Worker
from test_backtest_runs import SETTINGS, WEEKS, history, week
from test_demand_snapshots import committed
from test_ingestion import grants, new_tenant, runtime
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_master_data_commit import LAUNCHED
from test_master_data_commit import committed as committed_master_data
from test_series_profiles import EMPTY, history_from, history_until, launch_data, master_data

from horizon.core.db_roles import API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.lake import TenantLake
from horizon.core.model_weights import Weights
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.ml.calibration import Calibration
from horizon.modules.audit import api as audit
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import review, runs
from horizon.modules.forecasting.application.run_tables import RunTables, read_run_table
from horizon.modules.forecasting.domain.errors import HistoryTooShort
from horizon.modules.forecasting.domain.runs import RUN_LIFETIME, Pin, RunFailure, compared_with
from horizon.modules.forecasting.infrastructure import accuracy_table, runs_table
from horizon.modules.forecasting.workflows.forecast_run import CompleteInput, ForecastActivities
from horizon.modules.forecasting.workflows.run_input import RunInput
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory import api as inventory

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ACTOR = audit.Actor.system("t-test:forecast-run:test")
EVERY_MODEL = forecasting.RunSettings(window=WEEKS, backtest=SETTINGS)
# One challenger where a test is not about the models: every model makes a run take three times as long.
RUN_SETTINGS = replace(EVERY_MODEL, challengers=("ets",))
HORIZON = 6
COMPUTE = "-compute"
AS_OF = week(WEEKS)


def manifest(
    snapshot_id: uuid.UUID,
    *,
    as_of: date = AS_OF,
    scope: str = "default",
    settings: forecasting.RunSettings = RUN_SETTINGS,
) -> forecasting.RunManifest:
    return forecasting.RunManifest(scope, snapshot_id, as_of, HORIZON, settings.configuration())


async def produced(
    work: UnitOfWork, storage: ObjectStorage, tenant: TenantContext, plan: forecasting.RunManifest
) -> tuple[uuid.UUID, str]:
    """Register, compute and verify a run: its id and the output manifest's SHA-256."""
    run_id = uuid.uuid4()
    await runs.register_run(work, tenant, run_id, plan, code_version="test", actor=ACTOR)
    tables = await runs.compute_run(work, storage, tenant, run_id)
    return run_id, await runs.verify_run(storage, tenant, run_id, tables)


async def released(
    work: UnitOfWork, storage: ObjectStorage, tenant: TenantContext, plan: forecasting.RunManifest
) -> uuid.UUID:
    run_id, digest = await produced(work, storage, tenant, plan)
    await runs.complete_run(work, tenant, run_id, digest, actor=ACTOR)
    assert await runs.publish_run(work, tenant, run_id, actor=ACTOR)
    return run_id


async def events(work: UnitOfWork, tenant: TenantContext) -> list[dict[str, Any]]:
    async with work.transaction(tenant) as connection:
        found = await connection.execute(text("SELECT event_id, topic, payload FROM core.outbox ORDER BY created_at"))
        return [dict(row) for row in found.mappings()]


def scenario_with(tenants: list[TenantContext], scenario: Callable[..., Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(WORKER) as (work, storage):
            await scenario(work, storage, acme, await committed(acme, history()))

    asyncio.run(main())


def test_a_run_is_recorded_with_its_manifest(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id, plan = uuid.uuid4(), manifest(snapshot.id)
        run = await runs.register_run(work, acme, run_id, plan, code_version="abc123", actor=ACTOR)

        assert (run.status, run.snapshot_id, run.as_of, run.horizon) == ("running", snapshot.id, week(WEEKS), HORIZON)
        assert run.code_version == "abc123" and run.configuration == plan.configuration
        assert run.configuration_sha256 == plan.configuration_sha256 and len(run.configuration_sha256) == 64
        assert run.configuration["methods"] == RUN_SETTINGS.configuration()["methods"]
        again = await runs.register_run(work, acme, run_id, plan, code_version="other", actor=ACTOR)
        assert again == run  # a retry: nothing changes, the first worker's code version stays
        for other in (replace(plan, horizon=HORIZON + 1), manifest(snapshot.id, as_of=week(WEEKS - 1))):
            with pytest.raises(forecasting.RunInputsChanged):
                await runs.register_run(work, acme, run_id, other, code_version="abc123", actor=ACTOR)
        changed = {**plan.configuration, "methods": {"backtest": "rolling-origin-0"}}
        with pytest.raises(forecasting.RunInputsChanged):
            await runs.register_run(
                work, acme, uuid.uuid4(), replace(plan, configuration=changed), code_version="x", actor=ACTOR
            )

    scenario_with(tenants, scenario)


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


def test_a_run_publishes_the_weighted_forecast_of_its_members(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    shifted: list[set[str]] = []  # by each use of the calibration, whose shifts it takes
    apply = Calibration.apply

    def seen(shifts: Calibration, model: Any, *how: Any) -> Any:  # noqa: ANN401
        shifted.append({shifts.models[number] for number in model})
        return apply(shifts, model, *how)

    monkeypatch.setattr(Calibration, "apply", seen)

    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        plan = manifest(snapshot.id, settings=EVERY_MODEL)
        run_id, _ = await produced(work, storage, acme, plan)
        selection = {r["item_code"]: r for r in (await forecasting.read_selection(storage, acme, run_id)).to_pylist()}
        weights: dict[str, dict[str, float]] = {}
        for row in (await forecasting.read_selection_weights(storage, acme, run_id)).to_pylist():
            weights.setdefault(row["item_code"], {})[row["model"]] = row["weight"]
        assert set(weights) == set(selection) == set("ABC")
        assert shifted[-1] == {"chosen"}  # the last use is the final forecast: the average's own shifts
        assert any(len(used) > 1 for used in weights.values())
        for item, used in weights.items():
            assert selection[item]["model"] == "+".join(sorted(used))
            assert sum(used.values()) == pytest.approx(1) and 1 <= len(used) <= 3

        # The holdout: the points of the average are those of its members, which the run stores too.
        holdout = week(WEEKS - RUN_SETTINGS.backtest.horizon)
        average = (await forecasting.read_backtest(storage, acme, run_id, holdout, "chosen")).to_pylist()
        members = {
            model: {(r["item_code"], r["lag"]): r["forecast"] for r in rows}
            for model in {name for used in weights.values() for name in used}
            for rows in [(await forecasting.read_backtest(storage, acme, run_id, holdout, model)).to_pylist()]
        }
        for row in average:
            at = row["item_code"], row["lag"]
            expected = sum(weight * members[model][at] for model, weight in weights[at[0]].items())
            assert row["forecast"] == pytest.approx(expected)
            assert 0 <= row["p10"] <= row["p50"] <= row["p90"]
        scores = (await forecasting.read_backtest_scores(storage, acme, run_id)).to_pylist()
        scored = [s for s in scores if (s["window"], s["model"], s["scope"]) == ("holdout", "chosen", "all")]
        lags = (1, RUN_SETTINGS.backtest.horizon)
        total = next(s["absolute_error"] for s in scored if (s["lag_first"], s["lag_last"]) == lags)
        assert total == pytest.approx(sum(abs(r["forecast"] - r["recorded_quantity"]) for r in average if r["scored"]))

        rows = (await forecasting.read_forecast(storage, acme, run_id)).to_pylist()
        assert {r["item_code"]: r["model"] for r in rows} == {item: s["model"] for item, s in selection.items()}
        assert all(0 <= r["p10"] <= r["p50"] <= r["p90"] for r in rows)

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


def compared(plan: forecasting.RunManifest, previous: uuid.UUID) -> forecasting.RunManifest:
    return replace(plan, configuration=compared_with(plan.configuration, previous))


async def weights_by_item(
    storage: ObjectStorage, tenant: TenantContext, run_id: uuid.UUID
) -> dict[str, dict[str, float]]:
    found: dict[str, dict[str, float]] = {}
    for row in (await forecasting.read_selection_weights(storage, tenant, run_id)).to_pylist():
        found.setdefault(row["item_code"], {})[row["model"]] = row["weight"]
    return found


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


def test_a_pinned_model_is_used_recorded_and_scored(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        first = await released(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS - 1)))
        pins = (Pin(model="seasonal_naive", item_code="A"), Pin(model="ets", item_code="B"))
        plan = compared(manifest(snapshot.id, settings=replace(RUN_SETTINGS, pins=pins)), first)
        run_id = await released(work, storage, acme, plan)

        run = await runs.get_run(work, acme, run_id)
        assert (run.pins, run.compared_run_id) == (pins, first)
        rows = {r["item_code"]: r for r in (await forecasting.read_selection(storage, acme, run_id)).to_pylist()}
        assert [(rows[item]["model"], rows[item]["decided_by"]) for item in "AB"] == [
            ("seasonal_naive", "pinned"),
            ("ets", "pinned"),
        ]
        assert rows["C"]["decided_by"] in {"kept", "rule"}
        weights = await weights_by_item(storage, acme, run_id)
        assert (weights["A"], weights["B"]) == ({"seasonal_naive": 1.0}, {"ets": 1.0})

        holdout = week(WEEKS - RUN_SETTINGS.backtest.horizon)  # scored: the choice is the pinned model's forecast
        for item, model in (("A", "seasonal_naive"), ("B", "ets")):
            chosen, own = [
                [
                    row["forecast"]
                    for row in (await forecasting.read_backtest(storage, acme, run_id, holdout, name)).to_pylist()
                    if row["item_code"] == item
                ]
                for name in ("chosen", model)
            ]
            assert chosen == own
        made = (await forecasting.read_forecast(storage, acme, run_id)).to_pylist()
        assert {r["model"] for r in made if r["item_code"] == "A"} == {"seasonal_naive"}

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


WITH_INVENTORY = replace(RUN_SETTINGS, inventory=True)


def with_inventory(snapshot_id: uuid.UUID, inventory_id: uuid.UUID) -> forecasting.RunManifest:
    return replace(manifest(snapshot_id, settings=WITH_INVENTORY), inventory_snapshot_id=inventory_id)


async def one_row_of(storage: ObjectStorage, tenant: TenantContext, run_id: uuid.UUID, item: str) -> float:
    rows = (await forecasting.read_forecast(storage, tenant, run_id)).to_pylist()
    return float(next(row["forecast"] for row in rows if row["item_code"] == item))


def test_a_run_records_its_inventory_snapshot_and_passes_it_to_every_step(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, _: Any) -> None:
        snapshot = await committed(acme, history_until())  # A sells nothing from week 22 on, with empty shelves
        inventory = await committed_inventory(acme, balances(*EMPTY))
        without, _digest = await produced(work, storage, acme, manifest(snapshot.id))
        assert (await runs.get_run(work, acme, without)).inventory_snapshot_id is None

        plan = with_inventory(snapshot.id, inventory.id)
        run_id = uuid.uuid4()
        await runs.register_run(work, acme, run_id, plan, code_version="test", actor=ACTOR)
        tables = await runs.compute_run(work, storage, acme, run_id)
        await runs.verify_run(storage, acme, run_id, tables)
        run = await runs.get_run(work, acme, run_id)
        assert run.inventory_snapshot_id == inventory.id and run.has_manifest(plan)
        assert tables.count("items_not_sold") == tables.count("item_launches") == 1

        corrections = (await forecasting.read_corrections(storage, acme, run_id)).to_pylist()
        assert {(c["item_code"], c["found_by"]) for c in corrections if c["reason"] == "stockout"} == {
            ("A", "inventory")
        }
        last = (await forecasting.read_backtest(storage, acme, run_id, week(26), "seasonal_naive")).to_pylist()
        assert not any(row["scored"] for row in last if row["item_code"] == "A")
        assert await one_row_of(storage, acme, run_id, "A") > 9 > await one_row_of(storage, acme, without, "A")
        assert await one_row_of(storage, acme, run_id, "B") == await one_row_of(storage, acme, without, "B")

        await committed_master_data(acme, master_data("discontinued"))
        ended, _digest = await produced(work, storage, acme, plan)  # the final forecast knows the end of sales too
        assert await one_row_of(storage, acme, ended, "A") == await one_row_of(storage, acme, without, "A")

    scenario_with(tenants, scenario)


def test_the_forecast_leaves_the_time_before_a_launch_as_recorded(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, _: Any) -> None:
        launch = 24  # after most of the window, so that the forecast depends on what came before
        snapshot = await committed(acme, history_from(launch))
        inventory = await committed_inventory(acme, balances(*[("A", week(n), 0) for n in range(launch)]))
        plan = with_inventory(snapshot.id, inventory.id)
        found = []
        for day, asked in ((None, plan), (week(launch), plan), (None, manifest(snapshot.id))):
            await committed_master_data(acme, launch_data(day), LAUNCHED)
            run_id, _digest = await produced(work, storage, acme, asked)
            rows = (await forecasting.read_forecast(storage, acme, run_id)).to_pylist()
            found.append([row for row in rows if row["item_code"] == "A"])  # with its quantiles
        unknown, dated, without = found
        assert dated == without != unknown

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


def test_a_run_id_with_another_inventory_snapshot_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        globex = await new_tenant(tenants, "globex")
        first = await committed_inventory(acme, balances(("A", week(20), 0)))
        second = await committed_inventory(acme, balances(("A", week(21), 0)))
        theirs = await committed_inventory(globex, balances(("A", week(20), 0)))
        run_id, plan = uuid.uuid4(), with_inventory(snapshot.id, first.id)

        async def register(asked: forecasting.RunManifest, as_run: uuid.UUID) -> None:
            await runs.register_run(work, acme, as_run, asked, code_version="test", actor=ACTOR)

        await register(plan, run_id)
        await register(plan, run_id)  # a retry
        for other in (with_inventory(snapshot.id, second.id), manifest(snapshot.id)):
            with pytest.raises(forecasting.RunInputsChanged):
                await register(other, run_id)
        with pytest.raises(forecasting.RunInputsChanged, match="do not go together"):
            await register(replace(plan, inventory_snapshot_id=None), uuid.uuid4())
        with pytest.raises(forecasting.RunInputsChanged, match="do not go together"):
            await register(replace(manifest(snapshot.id), inventory_snapshot_id=first.id), uuid.uuid4())
        with pytest.raises(ingestion.InventorySnapshotNotFound):
            await register(with_inventory(snapshot.id, theirs.id), uuid.uuid4())

    scenario_with(tenants, scenario)


def test_a_changed_or_missing_table_stops_the_run_before_completion(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id = uuid.uuid4()
        await runs.register_run(work, acme, run_id, manifest(snapshot.id), code_version="test", actor=ACTOR)
        tables = await runs.compute_run(work, storage, acme, run_id)
        with pytest.raises(forecasting.OutputsInvalid):
            await runs.verify_run(storage, acme, run_id, [*tables, "never_written"])

        lake = TenantLake(storage, acme)
        part = lake.layout.forecast_run_table(run_id, "forecast").key + "part-00000.parquet"
        other = io.BytesIO()
        import pyarrow.parquet as pq

        pq.write_table(pa.table({"n": [1]}), other)
        other.seek(0)
        await storage.put(part, other, tags={"horizon-class": "outputs"}, content_type="application/octet-stream")
        with pytest.raises(forecasting.OutputsInvalid):
            await runs.verify_run(storage, acme, run_id, tables)
        assert (await forecasting.get_run(work, acme, run_id)).status == "running"

    scenario_with(tenants, scenario)


def test_completion_and_its_event_are_one_transaction(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id, digest = await produced(work, storage, acme, manifest(snapshot.id))

        async def broken(*_: object, **__: object) -> bool:
            raise RuntimeError("the database went away")

        with monkeypatch.context() as patched:
            patched.setattr(runs, "write_event", broken)
            with pytest.raises(RuntimeError):
                await runs.complete_run(work, acme, run_id, digest, actor=ACTOR)
        assert (await forecasting.get_run(work, acme, run_id)).status == "running"
        assert await events(work, acme) == []

        done = await runs.complete_run(work, acme, run_id, digest, actor=ACTOR)
        assert await runs.complete_run(work, acme, run_id, digest, actor=ACTOR) == done  # a retry
        assert (done.status, done.output_manifest_sha256) == ("completed", digest) and done.finished_at is not None
        [event] = await events(work, acme)
        assert event["topic"] == forecasting.COMPLETED_TOPIC
        assert event["payload"] == {
            "run_id": str(run_id),
            "scope": "default",
            "snapshot_id": str(snapshot.id),
            "as_of": week(WEEKS).isoformat(),
            "output_manifest_sha256": digest,
            "requested_by": None,
        }

    scenario_with(tenants, scenario)


def test_the_pointer_waits_for_projections_and_never_moves_back(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        first = await released(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS - 1)))
        assert (await forecasting.published_run(work, acme, "default")).id == first  # type: ignore[union-attr]

        newer, digest = await produced(work, storage, acme, manifest(snapshot.id))
        await runs.complete_run(work, acme, newer, digest, actor=ACTOR)
        loaded = False

        async def projection(context: TenantContext, run_id: uuid.UUID) -> bool:
            assert (context, run_id) == (acme, newer)
            return loaded

        with pytest.raises(forecasting.ProjectionsNotReady):
            await runs.publish_run(work, acme, newer, actor=ACTOR, projections=[projection])
        # Completed, and its projection still loading: planners see the previous run.
        assert (await forecasting.published_run(work, acme, "default")).id == first  # type: ignore[union-attr]
        loaded = True
        assert await runs.publish_run(work, acme, newer, actor=ACTOR, projections=[projection])
        assert await runs.publish_run(work, acme, newer, actor=ACTOR)  # a retry
        assert (await forecasting.published_run(work, acme, "default")).id == newer  # type: ignore[union-attr]

        older, digest = await produced(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS - 2)))
        await runs.complete_run(work, acme, older, digest, actor=ACTOR)
        assert not await runs.publish_run(work, acme, older, actor=ACTOR)  # completed late, as of an older date
        assert (await forecasting.published_run(work, acme, "default")).id == newer  # type: ignore[union-attr]
        assert await forecasting.published_run(work, acme, "other") is None

    scenario_with(tenants, scenario)


def test_a_failed_or_cancelled_run_never_completes_or_publishes(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id, digest = await produced(work, storage, acme, manifest(snapshot.id))
        assert await runs.end_run(work, acme, run_id, forecasting.RunStatus.CANCELLED, actor=ACTOR) == "cancelled"
        assert await runs.end_run(work, acme, run_id, forecasting.RunStatus.FAILED, actor=ACTOR) == "cancelled"
        with pytest.raises(forecasting.RunNotRunning):
            await runs.complete_run(work, acme, run_id, digest, actor=ACTOR)
        with pytest.raises(forecasting.RunNotCompleted):
            await runs.publish_run(work, acme, run_id, actor=ACTOR)
        with pytest.raises(forecasting.RunNotRunning):
            await runs.compute_run(work, storage, acme, run_id)
        assert await forecasting.published_run(work, acme, "default") is None and await events(work, acme) == []

    scenario_with(tenants, scenario)


def test_a_failed_run_keeps_why(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id, failed = uuid.uuid4(), forecasting.RunStatus.FAILED
        await runs.register_run(work, acme, run_id, manifest(snapshot.id), code_version="x", actor=ACTOR)
        assert await runs.end_run(work, acme, run_id, failed, actor=ACTOR, failure=RunFailure.TIMED_OUT) == "failed"
        # A repeated end changes nothing, as the first one was committed.
        assert await runs.end_run(work, acme, run_id, failed, actor=ACTOR, failure=RunFailure.FAILED) == "failed"
        assert (await runs.get_run(work, acme, run_id)).error_code == "run_timed_out"
        async with runtime(API) as (reader, _):
            wanted = audit.EventFilter(action="forecast_run.failed")
            found, _ = await audit.list_events(reader, acme, wanted, PageParams(10, None))
        assert [(event.target_id, event.details) for event in found] == [(str(run_id), {"error_code": "run_timed_out"})]
        # Only a failed run has a reason, and only a code is one.
        for change in ("status = 'cancelled'", "error_code = 'Traceback: /srv/lake'"):
            with pytest.raises(IntegrityError):
                async with work.transaction(acme) as connection:
                    await connection.execute(text(f"UPDATE forecasting.runs SET {change}"))  # noqa: S608 - constants

    scenario_with(tenants, scenario)


def test_a_run_without_a_recorded_period_fails_instead_of_ending_empty(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id = uuid.uuid4()
        plan = manifest(snapshot.id, as_of=week(0))  # the window ends where the data starts
        await runs.register_run(work, acme, run_id, plan, code_version="x", actor=ACTOR)
        with pytest.raises(HistoryTooShort):
            await runs.compute_run(work, storage, acme, run_id)

    scenario_with(tenants, scenario)


def test_a_history_inside_the_holdout_alone_still_makes_a_run(migrated: str, tenants: list[TenantContext]) -> None:
    """No origin knows a series: the shortest history the API lets through, with every model (issue #434)."""

    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id, _ = await produced(work, storage, acme, manifest(snapshot.id, as_of=week(2), settings=EVERY_MODEL))
        forecast = await read_run_table(storage, acme, run_id, "forecast")
        assert set(forecast.column("item_code").to_pylist()) == {"A", "B"}  # C starts later

    scenario_with(tenants, scenario)


def test_a_run_whose_end_nobody_marked_is_read_as_failed(migrated: str, tenants: list[TenantContext]) -> None:
    """In the list, its filter, the run itself, and what a schedule and retention ask."""

    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id, plan = uuid.uuid4(), manifest(snapshot.id)
        run = await runs.register_run(work, acme, run_id, plan, code_version="x", actor=ACTOR)
        values = {name: getattr(run, name) for name in ("scope", "snapshot_id", "inventory_snapshot_id", "as_of")}
        values |= {"horizon": run.horizon, "configuration_sha256": run.configuration_sha256}

        async def seen() -> tuple[Any, ...]:
            page = PageParams(10, None)
            listed = {
                status: [one.run.id for one in (await review.list_runs(work, acme, page, status=status))[0]]
                for status in (forecasting.RunStatus.RUNNING, forecasting.RunStatus.FAILED)
            }
            one = (await review.get_review(work, acme, run_id)).summary.run
            [same_one] = [found.run for found in (await review.list_runs(work, acme, page))[0]]
            assert (one.status, one.error_code) == (same_one.status, same_one.error_code)
            async with work.transaction(acme) as connection:
                same = await runs_table.same_run(connection, values)
                [kept] = await runs_table.runs_for_retention(connection)
            return one.status, one.error_code, listed["running"], listed["failed"], same, kept.status

        assert await seen() == ("running", None, [run_id], [], run_id, "running")
        async with work.transaction(acme) as connection:
            old = {"at": datetime.now(UTC) - RUN_LIFETIME - timedelta(minutes=1)}
            await connection.execute(text("UPDATE forecasting.runs SET created_at = CAST(:at AS timestamptz)"), old)
        assert await seen() == ("failed", "run_lost", [], [run_id], None, "failed")

    scenario_with(tenants, scenario)


def test_a_failed_run_writes_its_event_once_with_the_user_who_asked(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        del storage
        for user in ("user-ana", None):
            run_id = uuid.uuid4()
            plan = manifest(snapshot.id)
            await runs.register_run(work, acme, run_id, plan, code_version="test", actor=ACTOR, requested_by=user)
            for _ in "12":  # a retried step
                assert await runs.end_run(work, acme, run_id, forecasting.RunStatus.FAILED, actor=ACTOR) == "failed"
            event = (await events(work, acme))[-1]
            assert event["topic"] == forecasting.FAILED_TOPIC
            assert event["payload"] == {"run_id": str(run_id), "scope": plan.scope, "requested_by": user}
        assert len(await events(work, acme)) == 2

    scenario_with(tenants, scenario)


def test_another_tenant_sees_no_run_pointer_or_event(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        run_id = await released(work, storage, acme, manifest(snapshot.id))
        globex = await new_tenant(tenants, "globex")

        with pytest.raises(forecasting.RunNotFound):
            await forecasting.get_run(work, globex, run_id)
        assert await forecasting.published_run(work, globex, "default") is None
        assert await events(work, globex) == []
        with pytest.raises(ingestion.SnapshotNotFound):  # its snapshot is not globex's
            await runs.register_run(work, globex, uuid.uuid4(), manifest(snapshot.id), code_version="x", actor=ACTOR)
        with pytest.raises(forecasting.RunNotFound):
            await runs.publish_run(work, globex, run_id, actor=ACTOR)

    scenario_with(tenants, scenario)


# The workflow, on the local Temporal server.


@dataclass(frozen=True)
class _Resources:
    unit_of_work: UnitOfWork
    storage: ObjectStorage
    code_version: str = "test"


class Flaky(ForecastActivities):
    """Every activity fails its first attempt after doing its work, as a lost worker would."""

    failed: set[str]

    def __init__(self, *args: Any) -> None:  # noqa: ANN401
        super().__init__(*args)
        self.failed = set()

    def _once(self, name: str) -> None:
        if name not in self.failed:
            self.failed.add(name)
            raise RuntimeError(f"{name}: the worker went away")

    @activity.defn(name="forecasting.register")
    async def register(self, arg: RunInput) -> str:  # type: ignore[override]
        done = await super().register(arg)
        self._once("register")
        return done

    @activity.defn(name="forecasting.compute")
    async def compute(self, arg: RunInput) -> list[str]:  # type: ignore[override]
        done = await super().compute(arg)
        self._once("compute")
        return done

    @activity.defn(name="forecasting.complete")
    async def complete(self, arg: CompleteInput) -> str:  # type: ignore[override]
        done = await super().complete(arg)
        self._once("complete")
        return done

    @activity.defn(name="forecasting.publish")
    async def publish(self, arg: RunInput) -> bool:  # type: ignore[override]
        done = await super().publish(arg)
        self._once("publish")
        return done


class Stuck(ForecastActivities):
    """Compute waits until the test lets it go."""

    def __init__(self, *args: Any) -> None:  # noqa: ANN401
        super().__init__(*args)
        self.started, self.release = asyncio.Event(), asyncio.Event()

    @activity.defn(name="forecasting.compute")
    async def compute(self, arg: RunInput) -> list[str]:  # type: ignore[override]
        self.started.set()
        await self.release.wait()
        return []


def with_worker(
    tenants: list[TenantContext], make: type[ForecastActivities], scenario: Callable[..., Awaitable[None]]
) -> None:
    queue = f"test-forecast-{uuid.uuid4().hex[:8]}"

    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        client = await connect(load_settings())
        async with runtime(WORKER) as (work, storage):
            made = make(work, storage, "test")
            steps = [made.register, made.verify, made.complete, made.projections, made.publish, made.end]
            interceptors = [TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))]
            async with (
                Worker(
                    client,
                    task_queue=queue,
                    workflows=list(forecasting.WORKFLOWS),
                    activities=steps,
                    interceptors=interceptors,
                ),
                Worker(
                    client,
                    task_queue=queue + COMPUTE,
                    activities=[made.compute, inventory.InventoryActivities(work, storage).segment],
                    interceptors=interceptors,
                ),
            ):
                await scenario(client, queue, made, work, acme, snapshot)

    asyncio.run(main())


def handle_of(client: Client, tenant: TenantContext, run_id: uuid.UUID) -> Any:  # noqa: ANN401
    return client.get_workflow_handle(workflow_id(str(tenant.tenant_id), forecasting.RUN_KIND, str(run_id)))


def test_a_run_on_demand_starts_once_and_survives_retried_steps(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(
        client: Client, queue: str, made: Flaky, work: UnitOfWork, acme: TenantContext, snapshot: Any
    ) -> None:
        plan = manifest(snapshot.id)
        run_id = await forecasting.start_forecast_run(
            client,
            grants(),
            StartedRuns.in_postgres(work),
            acme,
            plan,
            requested_by="user-ana",
            task_queue=queue,
            compute_queue=queue + COMPUTE,
        )
        assert (
            await forecasting.start_forecast_run(
                client,
                grants(),
                StartedRuns.in_postgres(work),
                acme,
                plan,
                run_id=run_id,
                task_queue=queue,
                compute_queue=queue + COMPUTE,
            )
            == run_id
        )

        assert await handle_of(client, acme, run_id).result() is True
        assert made.failed == {"register", "compute", "complete", "publish"}  # each step ran twice
        async with work.transaction(acme) as connection:  # the complete step recorded it, once
            accuracy = await accuracy_table.get_accuracy(connection, run_id)
        assert accuracy is not None and accuracy.lag_first == min(SETTINGS.decision_lag)
        run = await forecasting.get_run(work, acme, run_id)
        async with runtime(WORKER) as (_, storage):
            lake = TenantLake(storage, acme)
            listed = json.loads(await lake.read_file(lake.layout.forecast_run(run_id), forecasting.OUTPUT_MANIFEST))
        assert inventory.SEGMENTS in {table["name"] for table in listed["tables"]}  # verified with the others (#111)
        assert run.status == "completed" and (await forecasting.published_run(work, acme, "default")).id == run_id  # type: ignore[union-attr]
        [event] = await events(work, acme)  # once, with the user who asked
        assert (event["payload"]["run_id"], event["payload"]["requested_by"]) == (str(run_id), "user-ana")

    with_worker(tenants, Flaky, scenario)


def test_a_cancelled_run_is_marked_and_the_previous_run_stays_published(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(
        client: Client, queue: str, made: Stuck, work: UnitOfWork, acme: TenantContext, snapshot: Any
    ) -> None:
        async with runtime(WORKER) as (_, storage):
            previous = await released(work, storage, acme, manifest(snapshot.id, as_of=week(WEEKS - 1)))
        run_id = await forecasting.start_forecast_run(
            client,
            grants(),
            StartedRuns.in_postgres(work),
            acme,
            manifest(snapshot.id),
            task_queue=queue,
            compute_queue=queue + COMPUTE,
        )
        await asyncio.wait_for(made.started.wait(), 30)

        await forecasting.cancel_forecast_run(client, acme, run_id)
        with pytest.raises(WorkflowFailureError):
            await handle_of(client, acme, run_id).result()
        made.release.set()
        assert (await forecasting.get_run(work, acme, run_id)).status == "cancelled"
        assert (await forecasting.published_run(work, acme, "default")).id == previous  # type: ignore[union-attr]

    with_worker(tenants, Stuck, scenario)


def test_a_run_that_cannot_register_fails_with_its_own_cause(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(
        client: Client, queue: str, made: ForecastActivities, work: UnitOfWork, acme: TenantContext, snapshot: Any
    ) -> None:
        plan = manifest(uuid.uuid4())  # no such snapshot
        run_id = await forecasting.start_forecast_run(
            client, grants(), StartedRuns.in_postgres(work), acme, plan, task_queue=queue, compute_queue=queue + COMPUTE
        )
        with pytest.raises(WorkflowFailureError) as failed:
            await handle_of(client, acme, run_id).result()
        assert failed.value.cause.cause.type == "demand_snapshot_not_found"  # type: ignore[union-attr]
        with pytest.raises(forecasting.RunNotFound):
            await forecasting.get_run(work, acme, run_id)

    with_worker(tenants, ForecastActivities, scenario)


def test_a_run_that_fails_keeps_the_modules_code_at_the_first_attempt(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(
        client: Client, queue: str, made: ForecastActivities, work: UnitOfWork, acme: TenantContext, snapshot: Any
    ) -> None:
        short = replace(RUN_SETTINGS, window=2 * SETTINGS.horizon)  # the API refuses it; a schedule could repeat it
        run_id = await forecasting.start_forecast_run(
            client,
            grants(),
            StartedRuns.in_postgres(work),
            acme,
            manifest(snapshot.id, settings=short),
            task_queue=queue,
            compute_queue=queue + COMPUTE,
        )
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(handle_of(client, acme, run_id).result(), 30)
        run = await forecasting.get_run(work, acme, run_id)
        assert (run.status, run.error_code) == ("failed", "history_too_short")

    with_worker(tenants, ForecastActivities, scenario)


def test_publishers_racing_leave_the_newest_run_published(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        async def completed(as_of: date, scope: str) -> uuid.UUID:
            run_id, digest = await produced(work, storage, acme, manifest(snapshot.id, as_of=as_of, scope=scope))
            await runs.complete_run(work, acme, run_id, digest, actor=ACTOR)
            return run_id

        for scope, newest_first in (("race-a", False), ("race-b", True)):  # both start with no pointer
            oldest, newest = await completed(week(WEEKS - 2), scope), await completed(AS_OF, scope)
            order = (newest, oldest) if newest_first else (oldest, newest)
            await asyncio.gather(*(runs.publish_run(work, acme, run, actor=ACTOR) for run in order))
            assert (await forecasting.published_run(work, acme, scope)).id == newest  # type: ignore[union-attr]
        middle = await completed(week(WEEKS - 1), "race-b")
        moved = await asyncio.gather(*(runs.publish_run(work, acme, middle, actor=ACTOR) for _ in range(4)))
        assert moved == [False] * 4
        assert (await forecasting.published_run(work, acme, "race-b")).id == newest  # type: ignore[union-attr]

    scenario_with(tenants, scenario)


def test_a_run_makes_calendar_features_for_its_window_and_horizon(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        insert = text(
            "INSERT INTO forecasting.events (tenant_id, id, kind, name, starts_on, ends_on, recorded_at)"
            " VALUES (:tenant, :id, 'promotion', 'x', :first, :last, :recorded)"
        )
        async with runtime(API) as (api_work, _), api_work.transaction(acme) as connection:
            for recorded in (week(WEEKS - 5), None):  # known at the as-of date, and recorded now: too late
                await connection.execute(
                    insert,
                    {
                        "tenant": acme.tenant_id,
                        "id": uuid.uuid4(),
                        "first": week(WEEKS + 1),
                        "last": week(WEEKS + 1) + timedelta(days=6 if recorded else 13),
                        "recorded": recorded or datetime.now(UTC),
                    },
                )
        run_id = uuid.uuid4()
        await runs.register_run(work, acme, run_id, manifest(snapshot.id), code_version="test", actor=ACTOR)
        tables = await runs.compute_run(work, storage, acme, run_id)
        assert "calendar_features" in tables
        features = await forecasting.read_calendar_features(storage, acme, run_id)

        periods = features.column("period").to_pylist()
        assert periods == [week(n) for n in range(WEEKS + HORIZON)]  # the window, then the horizon
        assert features.column("location_code").null_count == features.num_rows  # the grain has no location
        rows = {row["period"]: row for row in features.to_pylist()}
        assert rows[week(WEEKS + 1)]["event_days_promotion"] == 7  # only the event known at the as-of date
        assert rows[week(WEEKS + 2)]["event_days_promotion"] == 0
        assert rows[date(2026, 9, 7)]["holidays_national"] == 1  # Independência, in the horizon
        assert rows[date(2026, 9, 7)]["working_days"] == 4
        again = await runs.compute_run(work, storage, acme, run_id)  # a retry keeps the table
        assert again == tables
        assert (await forecasting.read_calendar_features(storage, acme, run_id)).equals(features)


def test_a_run_with_a_pretrained_model_fetches_its_weights_and_scores_it(
    migrated: str,
    tenants: list[TenantContext],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    small_chronos: Callable[[Path], Weights],
) -> None:
    from horizon.core import model_weights
    from horizon.core.db_roles import ADMIN
    from horizon.ml.foundation import PRETRAINED

    weights = replace(small_chronos(tmp_path / "model"), revision=uuid.uuid4().hex + "0" * 8)
    monkeypatch.setitem(PRETRAINED, "chronos_bolt_small", weights)
    settings = forecasting.RunSettings(window=WEEKS, backtest=SETTINGS, challengers=("ets", "chronos_bolt_small"))

    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext, snapshot: Any) -> None:
        plan = forecasting.RunManifest("default", snapshot.id, AS_OF, HORIZON, settings.configuration())
        with pytest.raises(forecasting.ForecastingError, match="at most 64 periods"):  # the model's one pass
            await runs.register_run(work, acme, uuid.uuid4(), replace(plan, horizon=65), code_version="t", actor=ACTOR)
        missing = uuid.uuid4()
        await runs.register_run(work, acme, missing, plan, code_version="test", actor=ACTOR)
        with pytest.raises(forecasting.ModelWeightsUnavailable):  # not published yet
            await runs.compute_run(work, storage, acme, missing, model_cache=tmp_path / "cache")

        operator = ObjectStorage.from_settings(load_settings(local_database_role=ADMIN))
        try:
            await model_weights.publish(operator, weights, tmp_path / "model")
        finally:
            operator.close()
        run_id = uuid.uuid4()
        await runs.register_run(work, acme, run_id, plan, code_version="test", actor=ACTOR)
        tables = await runs.compute_run(work, storage, acme, run_id, model_cache=tmp_path / "cache")
        await runs.verify_run(storage, acme, run_id, tables)

        run = await forecasting.get_run(work, acme, run_id)
        assert run.configuration["weights"] == {"chronos_bolt_small": weights.sha256}
        scores = (await read_run_table(storage, acme, run_id, "backtest_scores")).to_pylist()
        assert {"seasonal_naive", "ets", "chronos_bolt_small"} <= {r["model"] for r in scores}
        rows = (await forecasting.read_forecast(storage, acme, run_id)).to_pylist()
        assert len(rows) == 3 * HORIZON and all(0 <= r["p10"] <= r["p50"] <= r["p90"] for r in rows)

    scenario_with(tenants, scenario)
