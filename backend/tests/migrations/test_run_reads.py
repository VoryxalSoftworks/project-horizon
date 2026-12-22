"""The forecast review's reads (issue #102): a tenant's runs, one run's manifest and accuracy, its series and one
series' chart from its ClickHouse projection, through the API. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from test_backtest_runs import WEEKS, history, week
from test_clickhouse_projections import serving
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, manifest, produced
from test_ingestion import new_tenant, runtime
from test_upload_routes import VIEWER, Api, HeaderIdentity

from horizon.core.clickhouse import provision_tenant
from horizon.core.db_roles import WORKER
from horizon.core.http.pagination import encode_cursor, query_digest
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import export_files, runs
from horizon.modules.forecasting.domain.review import SEASON_LENGTH, seasonal_naive

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


@dataclass
class Review:
    api: Api
    acme: TenantContext
    work: Any
    storage: Any
    serving: Any
    snapshot: Any
    tenants: list[TenantContext]

    async def run(self, *, project: bool = True, scope: str = "default", as_of: date | None = None) -> uuid.UUID:
        """A completed run with its accuracy, projected unless `project` is false."""
        plan = manifest(self.snapshot.id, scope=scope) if as_of is None else manifest(self.snapshot.id, as_of=as_of)
        run_id, digest = await produced(self.work, self.storage, self.acme, plan)
        accuracy = await export_files.holdout_accuracy(self.work, self.storage, self.acme, run_id)
        await runs.complete_run(self.work, self.acme, run_id, digest, actor=ACTOR, accuracy=accuracy)
        if project:
            s = self.serving
            await forecasting.project_run(self.work, self.storage, s.clickhouse, s.identities, self.acme, run_id)
        return run_id

    async def get(self, path: str, tenant: TenantContext | None = None, **params: str) -> httpx.Response:
        headers = self.api.caller(tenant or self.acme, VIEWER)
        return await self.api.http.get(f"/v1{path}", headers=headers, params=params)


def reviewing(tenants: list[TenantContext], scenario: Callable[[Review], Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            serving() as s,
            runtime(WORKER) as (work, storage),
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
            await scenario(Review(Api(http, app), acme, work, storage, s, snapshot, tenants))

    asyncio.run(main())


def test_a_run_lists_its_series_and_draws_one_from_the_projection(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run()
        first = await r.get(f"/forecast-runs/{run_id}/series", limit="2")
        rest = await r.get(f"/forecast-runs/{run_id}/series", cursor=first.json()["next_cursor"])
        listed = first.json()["items"] + rest.json()["items"]
        chart = await r.get(f"/forecast-runs/{run_id}/series/{listed[0]['series_id']}")

        assert first.status_code == 200, first.text
        assert sorted(series["item_code"] for series in listed) == ["A", "B", "C"]
        body = chart.json()
        assert chart.status_code == 200, chart.text
        assert body["series"] == listed[0]
        assert len(body["forecast"]) == manifest(r.snapshot.id).horizon
        assert all(
            point["quantiles"] == sorted(point["quantiles"], key=lambda q: q["level"]) for point in body["forecast"]
        )
        days = [date.fromisoformat(period["period_start"]) for period in body["history"]]
        assert days == sorted(days) and days[-1] < date.fromisoformat(body["forecast"][0]["period_start"])
        assert len(body["history"]) == 3 * SEASON_LENGTH["week"]  # every period, known or not
        assert [p["period_start"] for p in body["seasonal_naive"]] == [p["period_start"] for p in body["forecast"]]

    reviewing(tenants, scenario)


def test_seasonal_naive_repeats_the_recorded_history(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run()
        found = await r.get(f"/forecast-runs/{run_id}/series", search="b")
        assert found.status_code == 200, found.text
        series = found.json()["items"]
        body = (await r.get(f"/forecast-runs/{run_id}/series/{series[0]['series_id']}")).json()

        recorded = [period["value"] for period in body["history"]]
        expected = seasonal_naive(recorded, len(body["forecast"]), SEASON_LENGTH["week"])
        assert [series_["item_code"] for series_ in series] == ["B"]  # the search
        assert [period["value"] for period in body["seasonal_naive"]] == pytest.approx(expected)
        assert any(value is not None and value > 0 for value in recorded)

    reviewing(tenants, scenario)


def test_the_run_shows_its_manifest_accuracy_and_published_time(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run()
        before = (await r.get(f"/forecast-runs/{run_id}")).json()
        await runs.publish_run(r.work, r.acme, run_id, actor=ACTOR)
        after = (await r.get(f"/forecast-runs/{run_id}")).json()
        listed = (await r.get("/forecast-runs", scope="default")).json()["items"]
        holdout = export_files.holdout_report(
            await forecasting.read_backtest_scores(r.storage, r.acme, run_id),
            runs.RunSettings.from_configuration(manifest(r.snapshot.id).configuration).backtest.decision_lag,
        ).to_pylist()
        row = next(line for line in holdout if line["scope"] == "all" and line["decision_lag"])

        assert (before["snapshot_id"], before["as_of"]) == (
            str(r.snapshot.id),
            manifest(r.snapshot.id).as_of.isoformat(),
        )
        assert before["published_at"] is None and after["published_at"] is not None
        assert before["projected"] is True and before["status"] == "completed"
        assert before["accuracy"]["wape"] == pytest.approx(row["wape"])
        assert before["accuracy"]["bias"] == pytest.approx(row["bias"])
        assert before["accuracy"]["seasonal_naive_wape"] == pytest.approx(row["seasonal_naive_wape"])
        assert [run["id"] for run in listed] == [str(run_id)]

    reviewing(tenants, scenario)


def test_runs_are_listed_newest_first_a_page_at_a_time(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        made = [await r.run(project=False, scope=f"scope-{number}") for number in range(3)]
        first = (await r.get("/forecast-runs", limit="2")).json()
        rest = (await r.get("/forecast-runs", limit="2", cursor=first["next_cursor"])).json()

        assert [run["id"] for run in first["items"] + rest["items"]] == [str(run) for run in reversed(made)]
        assert rest["next_cursor"] is None

    reviewing(tenants, scenario)


def test_a_run_not_projected_yet_is_409(migrated: str, clickhouse_database: str, tenants: list[TenantContext]) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run(project=False)
        listed = await r.get(f"/forecast-runs/{run_id}/series")
        read = (await r.get(f"/forecast-runs/{run_id}")).json()

        assert listed.status_code == 409 and listed.json()["code"] == "run_not_projected"
        assert read["projected"] is False

    reviewing(tenants, scenario)


def test_another_tenants_run_and_series_are_not_found(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run()
        series_id = (await r.get(f"/forecast-runs/{run_id}/series")).json()["items"][0]["series_id"]
        globex = await new_tenant(r.tenants, "globex")
        await provision_tenant(r.serving.clickhouse, r.serving.admin, r.serving.identities, globex.tenant_id)

        answers = [
            await r.get(f"/forecast-runs/{run_id}", globex),
            await r.get(f"/forecast-runs/{run_id}/series", globex),
            await r.get(f"/forecast-runs/{run_id}/series/{series_id}", globex),
        ]
        listed = (await r.get("/forecast-runs", globex)).json()

        assert [answer.status_code for answer in answers] == [404, 404, 404]
        assert listed["items"] == []

    reviewing(tenants, scenario)


def test_a_series_the_run_does_not_have_is_404(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run()
        missing = await r.get(f"/forecast-runs/{run_id}/series/12345")
        too_big = await r.get(f"/forecast-runs/{run_id}/series/{2**64}")
        not_a_number = await r.get(f"/forecast-runs/{run_id}/series/abc")

        assert (missing.status_code, missing.json()["code"]) == (404, "series_not_found")
        assert too_big.status_code == 404 and not_a_number.status_code == 422

    reviewing(tenants, scenario)


def test_run_accuracy_is_isolated_per_tenant(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        await r.run(project=False)
        globex = await new_tenant(r.tenants, "globex")
        async with r.work.transaction(globex) as connection:
            seen = (await connection.exec_driver_sql("SELECT count(*) FROM forecasting.run_accuracy")).scalar()
        async with r.work.transaction(r.acme) as connection:
            own = (await connection.exec_driver_sql("SELECT count(*) FROM forecasting.run_accuracy")).scalar()

        assert (seen, own) == (0, 1)

    reviewing(tenants, scenario)


def test_the_chart_ends_its_history_before_the_first_forecast_period(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run(as_of=week(WEEKS) + timedelta(days=2))  # a Wednesday, inside the week it forecasts
        found = (await r.get(f"/forecast-runs/{run_id}/series", search="b")).json()["items"]
        body = (await r.get(f"/forecast-runs/{run_id}/series/{found[0]['series_id']}")).json()

        assert body["forecast"][0]["period_start"] == week(WEEKS).isoformat()
        assert body["history"][-1]["period_start"] == week(WEEKS - 1).isoformat()
        values = [period["value"] for period in body["history"]]
        assert values[-WEEKS:] == [6 if number % 3 == 0 else 0 for number in range(WEEKS)]  # B's recorded weeks
        assert set(values[:-WEEKS]) == {None}  # before the data starts

    reviewing(tenants, scenario)


def test_a_forged_or_reused_series_cursor_is_400(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run()
        key = query_digest("forecast-run-series", str(run_id), "")
        page = (await r.get(f"/forecast-runs/{run_id}/series", limit="1")).json()
        answers = [
            await r.get(f"/forecast-runs/{run_id}/series", cursor=encode_cursor(key, [-1])),
            await r.get(f"/forecast-runs/{run_id}/series", cursor=encode_cursor(key, [2**64])),
            await r.get(f"/forecast-runs/{run_id}/series", cursor=page["next_cursor"], search="b"),
        ]

        assert [(answer.status_code, answer.json()["code"]) for answer in answers] == [(400, "invalid_cursor")] * 3

    reviewing(tenants, scenario)


def test_a_superseded_run_keeps_its_published_time(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        older = await r.run(as_of=week(WEEKS - 1))
        await runs.publish_run(r.work, r.acme, older, actor=ACTOR)
        async with r.work.transaction(r.acme) as connection:  # as if published before `runs.published_at` existed
            await connection.execute(
                text("UPDATE forecasting.runs SET published_at = NULL WHERE id = :id"), {"id": older}
            )
        published = (await r.get(f"/forecast-runs/{older}")).json()["published_at"]  # from its pointer
        newer = await r.run()
        await runs.publish_run(r.work, r.acme, newer, actor=ACTOR)
        listed = {run["id"]: run["published_at"] for run in (await r.get("/forecast-runs")).json()["items"]}

        assert published is not None
        assert listed[str(older)] == published and listed[str(newer)] is not None
        assert (await forecasting.published_run(r.work, r.acme, "default")).id == newer  # type: ignore[union-attr]

    reviewing(tenants, scenario)


def test_a_tenant_cannot_write_accuracy_for_another_tenants_run(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(r: Review) -> None:
        run_id = await r.run(project=False)
        globex = await new_tenant(r.tenants, "globex")
        with pytest.raises(Exception, match="row-level security|violates"):
            async with r.work.transaction(globex) as connection:
                await connection.execute(
                    text(
                        "INSERT INTO forecasting.run_accuracy (tenant_id, run_id, lag_first, lag_last, series,"
                        " demand, wape, bias, seasonal_naive_wape, seasonal_naive_bias)"
                        " VALUES (:tenant, :run, 1, 1, 1, 1, 0, 0, 0, 0)"
                    ),
                    {"tenant": r.acme.tenant_id, "run": run_id},
                )

    reviewing(tenants, scenario)
