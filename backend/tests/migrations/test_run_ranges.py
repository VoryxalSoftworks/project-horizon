"""The ranges of groups of a run's series (issue #401), through the API and from ClickHouse. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_forecast_runs import RUN_SETTINGS, manifest, produced
from test_ingestion import new_tenant
from test_run_reads import ACTOR, Review, reviewing

from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.usefixtures("local_lake")]


async def errors_of(r: Review, run_id: object) -> dict[str, list[float]]:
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

        answer = await r.get(f"/forecast-runs/{run_id}/ranges")
        assert answer.status_code == 200, answer.text
        (total,) = answer.json()["items"]
        assert (total["code"], total["demand_type"], total["series"]) == ("", "", 3)
        points = [sum(row["forecast"] for row in rows if row["lag"] == lag) for lag in range(1, 7)]
        assert [period["forecast"] for period in total["periods"]] == pytest.approx(points)
        summed = [sum(column) for column in zip(*errors.values(), strict=True)]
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
                "sumForEach(errors) AS sums FROM forecast_errors WHERE run_id = {run:UUID} GROUP BY node",
                {"run": run_id, "codes": list(tree), "nodes": list(tree.values())},
            )
            assert {row["node"] for row in found} == set(tree.values())
            for row in found:
                members = [errors[item] for item, node in tree.items() if node == row["node"]]
                expected = [sum(column) for column in zip(*members, strict=True)]
                assert row["sums"] == pytest.approx(expected, abs=1e-3)
                assert forecasting.group_range([10.0], row["sums"], (0.1, 0.5, 0.9)) is not None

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
