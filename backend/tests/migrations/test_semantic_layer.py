"""Metric queries (issue #135) through the API, against the projections of real runs and balances. Run `make up` first,
then `pytest -m integration`."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from test_backtest_runs import WEEKS, week
from test_demand_snapshots import committed as committed_demand
from test_forecast_runs import ACTOR
from test_ingestion import new_tenant
from test_inventory_balances import stock
from test_inventory_snapshots import committed as committed_inventory
from test_run_ranges import TYPED
from test_run_reads import Review, reviewing
from test_upload_routes import VIEWER

from horizon.core.clickhouse import provision_tenant
from horizon.core.tenancy import TenantContext
from horizon.modules.copilot.infrastructure import metric_reads
from horizon.modules.forecasting.application import runs
from horizon.modules.ingestion import api as ingestion

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

DEMAND = {"first": week(0).isoformat(), "last": week(WEEKS).isoformat()}


async def ask(r: Review, tenant: TenantContext, *metrics: str, **rest: Any) -> httpx.Response:  # noqa: ANN401 - JSON
    body = {"version": 1, "metrics": list(metrics), **rest}
    return await r.api.http.post("/v1/metrics:query", headers=r.api.caller(tenant, VIEWER), json=body)


async def rows(r: Review, tenant: TenantContext, *metrics: str, **rest: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    answer = await ask(r, tenant, *metrics, **rest)
    assert answer.status_code == 200, answer.text
    found: list[dict[str, Any]] = answer.json()["rows"]
    return found


async def balances(r: Review, tenant: TenantContext, on_hand: int) -> None:
    lines = stock(("A", "L1", week(1), on_hand), ("A", "L2", week(1), 5), ("B", "L1", week(1), 7))
    snapshot = await committed_inventory(tenant, lines)
    s = r.serving
    await ingestion.load_balances(r.storage, s.clickhouse, s.identities, tenant, snapshot)


async def published(r: Review) -> str:
    run_id = await r.run()
    await runs.publish_run(r.work, r.acme, run_id, actor=ACTOR)
    return str(run_id)


@pytest.mark.slow
def test_the_numbers_are_those_of_the_run_and_stock_routes(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        assert (await ask(r, r.acme, "forecast_quantity")).json()["code"] == "run_not_found"  # none is published
        assert (await ask(r, r.acme, "stock_on_hand")).json()["code"] == "inventory_balances_missing"
        run_id = await published(r)

        ranges = (await r.get(f"/forecast-runs/{run_id}/ranges", by="item")).json()["items"]
        expected = {
            (one["code"], period["period_start"]): period["forecast"] for one in ranges for period in one["periods"]
        }
        answer = await ask(r, r.acme, "forecast_quantity", dimensions=["item", "period"])  # the published run
        assert answer.json()["run_id"] == run_id and not answer.json()["truncated"]
        found = {
            (row["dimensions"]["item"], row["dimensions"]["period"]): row["values"]["forecast_quantity"]
            for row in answer.json()["rows"]
        }
        assert found == pytest.approx(expected, abs=1e-3)
        (total,) = await rows(r, r.acme, "forecast_quantity", run_id=run_id)
        assert total["values"]["forecast_quantity"] == pytest.approx(sum(expected.values()), abs=1e-2)
        months = await rows(r, r.acme, "forecast_quantity", dimensions=["period"], bucket="month")
        assert all(row["dimensions"]["period"].endswith("-01") for row in months)
        assert sum(row["values"]["forecast_quantity"] for row in months) == pytest.approx(sum(expected.values()))

        # Demand is the history that the run was made from: C sold 7 a week from week 20 on.
        (sold,) = await rows(
            r, r.acme, "demand_quantity", "demand_value", filters=[{"dimension": "item", "codes": ["C"]}], **DEMAND
        )
        assert sold["values"] == {"demand_quantity": 7 * (WEEKS - 20), "demand_value": None}
        top = await ask(
            r, r.acme, "demand_quantity", dimensions=["item"], order_by="demand_quantity", limit=1, **DEMAND
        )
        assert top.json()["rows"][0]["dimensions"] == {"item": "A"} and top.json()["truncated"]

        await balances(r, r.acme, 11)
        answer = await ask(r, r.acme, "stock_on_hand", "stock_on_order", dimensions=["item"])
        assert answer.json()["balances_on"] == week(1).isoformat()
        assert [(row["dimensions"]["item"], row["values"]) for row in answer.json()["rows"]] == [
            ("A", {"stock_on_hand": 16, "stock_on_order": None}),
            ("B", {"stock_on_hand": 7, "stock_on_order": None}),
        ]
        for metric in ("forecast_quantity", "stock_on_hand"):  # nothing matches: no rows, and not a zero
            assert await rows(r, r.acme, metric, filters=[{"dimension": "item", "codes": ["NONE"]}]) == []
        no_key = await ask(r, r.acme, "forecast_quantity", dimensions=["location"])
        assert (no_key.status_code, no_key.json()["code"]) == (422, "invalid_metric_query")
        sent_tenant = await ask(r, r.acme, "stock_on_hand", tenant_id=str(r.acme.tenant_id))
        assert sent_tenant.json()["code"] == "validation_failed"

    reviewing(tenants, scenario)


@pytest.mark.slow
def test_a_tenant_reads_only_its_own_numbers(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await published(r)
        globex = await new_tenant(r.tenants, "globex")
        await provision_tenant(r.serving.clickhouse, r.serving.admin, r.serving.identities, globex.tenant_id)
        await balances(r, r.acme, 11)
        assert (await ask(r, globex, "stock_on_hand")).json()["code"] == "inventory_balances_missing"
        await balances(r, globex, 1000)

        # The same codes in both: each gets its own.
        for tenant, on_hand in ((r.acme, 23), (globex, 1012)):
            (total,) = await rows(r, tenant, "stock_on_hand")
            assert total["values"] == {"stock_on_hand": on_hand}
        for metric in ("forecast_quantity", "demand_quantity"):
            own = await ask(r, r.acme, metric, run_id=run_id, **DEMAND)
            other = await ask(r, globex, metric, run_id=run_id, **DEMAND)
            newest = await ask(r, globex, metric, **DEMAND)
            assert own.status_code == 200, own.text
            assert [one.json()["code"] for one in (other, newest)] == ["run_not_found"] * 2

    reviewing(tenants, scenario)


@pytest.mark.slow
def test_demand_types_are_never_added(migrated: str, clickhouse_database: str, tenants: list[TenantContext]) -> None:
    async def scenario(r: Review) -> None:
        lines = ["sku,week,qty,type"]
        for number in range(WEEKS):
            lines += [f"A,{week(number)},{10 + number % 3},order", f"A,{week(number)},100,shipment"]
        r.snapshot = await committed_demand(r.acme, ("\n".join(lines) + "\n").encode(), TYPED)
        await published(r)
        refused = await ask(r, r.acme, "demand_quantity", **DEMAND)
        assert refused.json()["code"] == "invalid_metric_query" and "never add up" in refused.json()["detail"]
        found = await rows(r, r.acme, "demand_quantity", dimensions=["demand_type"], **DEMAND)
        assert [row["dimensions"]["demand_type"] for row in found] == ["order", "shipment"]
        assert found[1]["values"]["demand_quantity"] == 100 * WEEKS

    reviewing(tenants, scenario)


@pytest.mark.slow
def test_a_query_that_reads_too_much_is_refused(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(r: Review) -> None:
        await published(r)
        monkeypatch.setattr(metric_reads, "MAX_ROWS_READ", 3)
        refused = await ask(r, r.acme, "forecast_quantity")
        assert (refused.status_code, refused.json()["code"]) == (422, "metric_query_too_large")

    reviewing(tenants, scenario)
