"""The ranges of groups of a run's series (issue #401), through the API and from ClickHouse. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest
from test_backtest_runs import WEEKS, week
from test_data_quality import SMALL
from test_demand_snapshots import committed
from test_forecast_runs import RUN_SETTINGS, manifest, produced
from test_ingestion import new_tenant
from test_run_reads import ACTOR, Review, reviewing

from horizon.core.canonical.contracts import Grain
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.application.run_tables import RunTables

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.usefixtures("local_lake")]


async def errors_of(r: Review, run_id: object) -> dict[str, list[float | None]]:
    table = await forecasting.read_forecast_errors(r.storage, r.acme, run_id)  # type: ignore[arg-type]
    return {row["item_code"]: row["errors"] for row in table.to_pylist()}


def test_the_total_and_each_item_have_a_range(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run()
        rows = (await forecasting.read_forecast(r.storage, r.acme, run_id)).to_pylist()
        errors = await errors_of(r, run_id)
        backtest = RUN_SETTINGS.backtest
        assert {len(one) for one in errors.values()} == {backtest.origins * backtest.horizon}
        assert None in errors["C"] and None not in errors["A"]  # C was not sold yet at the first origins

        answer = await r.get(f"/forecast-runs/{run_id}/ranges")
        assert answer.status_code == 200, answer.text
        (total,) = answer.json()["items"]
        assert (total["code"], total["demand_type"], total["series"]) == ("", "", 3)
        points = [sum(row["forecast"] for row in rows if row["lag"] == lag) for lag in range(1, 7)]
        assert [period["forecast"] for period in total["periods"]] == pytest.approx(points)
        summed = [sum(one for one in column if one is not None) for column in zip(*errors.values(), strict=True)]
        expected = forecasting.group_range(points, summed, (0.1, 0.5, 0.9))
        assert expected is not None
        for period, values in zip(total["periods"], expected, strict=True):
            assert [q["level"] for q in period["quantiles"]] == [0.1, 0.5, 0.9]
            assert [q["value"] for q in period["quantiles"]] == pytest.approx(values, abs=1e-3)
        assert any(period["quantiles"][0]["value"] < period["quantiles"][2]["value"] for period in total["periods"])

        # An item with one series has the range of the series, two pages of them.
        first = (await r.get(f"/forecast-runs/{run_id}/ranges", by="item", limit="2")).json()
        rest = (
            await r.get(f"/forecast-runs/{run_id}/ranges", by="item", limit="2", cursor=first["next_cursor"])
        ).json()
        items = first["items"] + rest["items"]
        assert [group["code"] for group in items] == ["A", "B", "C"] and rest["next_cursor"] is None
        for group in items:
            own = [row for row in rows if row["item_code"] == group["code"]]
            assert [[q["value"] for q in period["quantiles"]] for period in group["periods"]] == [
                [row["p10"], row["p50"], row["p90"]] for row in own
            ]

        # A second run with the same manifest answers the same.
        again = await r.run()
        repeated = await r.get(f"/forecast-runs/{again}/ranges")
        assert repeated.json() == answer.json()

    reviewing(tenants, scenario)


def test_groups_made_after_the_run_have_a_range(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    """The run stores no hierarchy, so a tree drawn after it, or two of them, can group its series: what the planning
    grid does with `sumForEach(errors)` and `group_range`."""

    async def scenario(r: Review) -> None:
        run_id = await r.run()
        errors = await errors_of(r, run_id)
        reader = await r.serving.identities.reader(r.acme.tenant_id)
        for tree in ({"A": "food", "B": "food", "C": "home"}, {"A": "x", "B": "y", "C": "x"}):
            found = await r.serving.clickhouse.query(
                reader,
                "SELECT transform(item_code, {codes:Array(String)}, {nodes:Array(String)}, '') AS node, "
                "sumForEach(errors) AS sums FROM forecast_errors_all WHERE run_id = {run:UUID} GROUP BY node",
                {"run": run_id, "codes": list(tree), "nodes": list(tree.values())},
            )
            assert {row["node"] for row in found} == set(tree.values())
            for row in found:
                members = [errors[item] for item, node in tree.items() if node == row["node"]]
                found_there = [[one for one in column if one is not None] for column in zip(*members, strict=True)]
                for got, there in zip(row["sums"], found_there, strict=True):  # type: ignore[call-overload]
                    assert got == (pytest.approx(sum(there), abs=1e-3) if there else None)

    reviewing(tenants, scenario)


TYPED = replace(
    SMALL,
    columns={**SMALL.columns, "demand_type": "type"},
    grain=Grain(frozenset({"item_code", "demand_type"}), "week"),
)


def test_demand_types_are_never_added_and_new_series_have_no_range(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        rows = ["sku,week,qty,type"]
        for number in range(WEEKS):
            rows += [f"{item},{week(number)},{10 + number % size},order" for item, size in (("A", 3), ("B", 5))]
            rows.append(f"A,{week(number)},{100 + number % 7},shipment")
            if number >= 24:  # after the last rolling origin: nothing of them was ever scored
                rows += [f"{item},{week(number)},5,pos" for item in "DE"]
        r.snapshot = await committed(r.acme, ("\n".join(rows) + "\n").encode(), TYPED)
        run_id = await r.run()

        totals, cursor = [], None
        while cursor is not None or not totals:  # one a page: a cursor stops between two types of the same code
            page = (
                await r.get(f"/forecast-runs/{run_id}/ranges", limit="1", **({"cursor": cursor} if cursor else {}))
            ).json()
            totals += page["items"]
            cursor = page["next_cursor"]
        assert [(one["code"], one["demand_type"], one["series"]) for one in totals] == [
            ("", "order", 2),
            ("", "pos", 2),
            ("", "shipment", 1),
        ]
        orders, new, shipments = (one["periods"][0] for one in totals)
        assert 15 < orders["forecast"] < 30 and shipments["forecast"] > 90
        assert len(orders["quantiles"]) == 3
        assert new["forecast"] > 0 and new["quantiles"] == []

    reviewing(tenants, scenario)


def test_a_run_backtested_before_ranges_existed_goes_on_without(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(r: Review) -> None:
        write = RunTables.write

        async def version_before(tables: RunTables, name: str, rows: Any) -> None:  # noqa: ANN401
            if name == "forecast":
                raise ConnectionError(name)  # its worker stopped after the backtest
            if name != "rolling_errors":
                await write(tables, name, rows)

        run_id = uuid.uuid4()
        await runs.register_run(r.work, r.acme, run_id, manifest(r.snapshot.id), code_version="old", actor=ACTOR)
        with monkeypatch.context() as patched:
            patched.setattr(RunTables, "write", version_before)
            with pytest.raises(ConnectionError):
                await runs.compute_run(r.work, r.storage, r.acme, run_id)
        names = await runs.compute_run(r.work, r.storage, r.acme, run_id)
        assert "forecast" in names and not {"rolling_errors", "forecast_errors"} & set(names)
        digest = await runs.verify_run(r.storage, r.acme, run_id, names)
        await runs.complete_run(r.work, r.acme, run_id, digest, actor=ACTOR)
        await forecasting.project_run(r.work, r.storage, r.serving.clickhouse, r.serving.identities, r.acme, run_id)
        answer = await r.get(f"/forecast-runs/{run_id}/ranges")
        assert (answer.status_code, answer.json()["code"]) == (409, "run_without_ranges")

    reviewing(tenants, scenario)


def test_what_has_no_range_says_why(migrated: str, clickhouse_database: str, tenants: list[TenantContext]) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run()
        before = manifest(r.snapshot.id, settings=replace(RUN_SETTINGS, rule=runs.BEST_MODEL))
        old, digest = await produced(r.work, r.storage, r.acme, before)
        await runs.complete_run(r.work, r.acme, old, digest, actor=ACTOR)
        waiting = await r.run(project=False)
        serving = r.serving
        await forecasting.project_run(r.work, r.storage, serving.clickhouse, serving.identities, r.acme, old)
        globex = await new_tenant(r.tenants, "globex")

        answers = [
            await r.get(f"/forecast-runs/{old}/ranges"),
            await r.get(f"/forecast-runs/{waiting}/ranges"),
            await r.get(f"/forecast-runs/{run_id}/ranges", by="location"),  # the series are items alone
            await r.get(f"/forecast-runs/{run_id}/ranges", globex),
            await r.get(f"/forecast-runs/{run_id}/ranges", by="colour"),
        ]
        assert [(answer.status_code, answer.json()["code"]) for answer in answers] == [
            (409, "run_without_ranges"),
            (409, "run_not_projected"),
            (422, "unknown_grouping"),
            (404, "run_not_found"),
            (422, "validation_failed"),
        ]

    reviewing(tenants, scenario)
