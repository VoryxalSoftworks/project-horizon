"""Exports of a completed forecast run (issue #151), through the API on a migrated throwaway database and the
local stack, with an export worker: the forecast with its history in CSV and XLSX, the holdout report, the
download link, expiry, audit and tenant isolation. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import urllib.request
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import pytest
from python_calamine import CalamineWorkbook
from sqlalchemy import text
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker
from test_backtest_runs import history, week
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, HORIZON, manifest, released
from test_ingestion import grants, new_tenant, runtime
from test_upload_routes import VIEWER, Api, HeaderIdentity, until

from horizon.core.db_roles import API, WORKER
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.http.pagination import PageParams
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.api import create_app
from horizon.ml import cleansing
from horizon.modules.audit import api as audit
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.forecasting.application.export_files import holdout_report
from horizon.modules.forecasting.domain import exports as domain
from horizon.modules.forecasting.http import router
from horizon.modules.forecasting.workflows import export_activities

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

WEEKS_OF_HISTORY = 30  # the run's window: test_forecast_runs.RUN_SETTINGS
SERIES = ("A", "B", "C")


@dataclass
class _Resources:
    unit_of_work: Any
    storage: Any


@dataclass
class Exports:
    api: Api
    acme: TenantContext
    run_id: uuid.UUID
    work: Any
    storage: Any
    tenants: list[TenantContext]


def with_exports(
    tenants: list[TenantContext], scenario: Callable[[Exports], Awaitable[None]], body: bytes | None = None
) -> None:
    """A completed run of acme on `body` (test_backtest_runs.history by default), the real app and a worker of
    the export queue."""

    async def run() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history() if body is None else body)
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        client = await connect(load_settings())
        async with runtime(WORKER) as (work, storage):
            run_id = await released(work, storage, acme, manifest(snapshot.id))
            async with (
                app.router.lifespan_context(app),
                Worker(
                    client,
                    task_queue=forecasting.EXPORT_TASK_QUEUE,
                    workflows=list(forecasting.EXPORT_WORKFLOWS),
                    activities=list(forecasting.export_activities(_Resources(work, storage))),
                    interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
                ),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
            ):
                await scenario(Exports(Api(http, app), acme, run_id, work, storage, tenants))

    asyncio.run(run())


async def requested(
    api: Api, context: TenantContext, run_id: uuid.UUID, kind: str, fmt: str, roles: tuple[str, ...] = VIEWER
) -> httpx.Response:
    body = {"kind": kind, "format": fmt}
    return await api.http.post(f"/v1/forecast-runs/{run_id}/exports", json=body, headers=api.caller(context, roles))


async def finished(api: Api, context: TenantContext, run_id: uuid.UUID, kind: str, fmt: str) -> dict[str, Any]:
    response = await requested(api, context, run_id, kind, fmt)
    assert response.status_code == 202, response.text
    assert response.headers["Location"] == f"/v1/exports/{response.json()['id']}"
    export_id = response.json()["id"]

    async def read() -> dict[str, Any]:
        found = await api.http.get(f"/v1/exports/{export_id}", headers=api.caller(context, VIEWER))
        assert found.status_code == 200, found.text
        body: dict[str, Any] = found.json()
        return body

    return await until(read, lambda body: body["status"] != "queued")


async def link(api: Api, context: TenantContext, export_id: str) -> httpx.Response:
    return await api.http.get(f"/v1/exports/{export_id}/download", headers=api.caller(context, VIEWER))


async def downloaded(api: Api, context: TenantContext, export_id: str) -> bytes:
    response = await link(api, context, export_id)
    assert response.status_code == 307, response.text
    with urllib.request.urlopen(response.headers["Location"], timeout=5) as file:  # noqa: S310 - the local stack
        return bytes(file.read())


def csv_rows(body: bytes) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = pacsv.read_csv(io.BytesIO(body)).to_pylist()
    return rows


def xlsx_rows(body: bytes) -> list[dict[str, Any]]:
    sheet = CalamineWorkbook.from_filelike(io.BytesIO(body)).get_sheet_by_index(0).to_python()
    header, *rows = sheet
    return [dict(zip(header, (None if value == "" else value for value in row), strict=True)) for row in rows]


def test_a_forecast_export_has_history_point_and_range_per_series_and_period(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Exports) -> None:
        exported = await finished(x.api, x.acme, x.run_id, "forecast", "csv")
        assert exported["status"] == "ready", exported
        rows = csv_rows(await downloaded(x.api, x.acme, exported["id"]))
        forecast = (await forecasting.read_forecast(x.storage, x.acme, x.run_id)).to_pylist()
        selection = {
            r["item_code"]: r for r in (await forecasting.read_selection(x.storage, x.acme, x.run_id)).to_pylist()
        }

        assert exported["rows"] == len(rows) == len(SERIES) * (WEEKS_OF_HISTORY + HORIZON)
        assert [r["item_code"] for r in rows] == [s for s in SERIES for _ in range(WEEKS_OF_HISTORY + HORIZON)]
        a = [r for r in rows if r["item_code"] == "A"]
        assert [r["kind"] for r in a] == ["history"] * WEEKS_OF_HISTORY + ["forecast"] * HORIZON
        assert [r["period_start"] for r in a] == [week(n) for n in range(WEEKS_OF_HISTORY + HORIZON)]
        assert (a[1]["recorded_quantity"], a[1]["observation_state"]) == (14, "observed")  # history() sold 14
        c = [r for r in rows if r["item_code"] == "C"]
        assert (c[0]["observation_state"], c[0]["recorded_quantity"]) == ("missing", None)  # C starts in week 20
        predicted = [r for r in rows if r["kind"] == "forecast"]
        assert [(r["forecast"], r["p10"], r["p50"], r["p90"]) for r in predicted] == [
            (r["forecast"], r["p10"], r["p50"], r["p90"]) for r in forecast
        ]
        assert all(r["recorded_quantity"] is None and r["quantity_used"] is None for r in predicted)
        assert all(r["forecast"] is None for r in rows if r["kind"] == "history")
        assert {r["item_code"]: r["model"] for r in rows} == {code: s["model"] for code, s in selection.items()}

        as_xlsx = await finished(x.api, x.acme, x.run_id, "forecast", "xlsx")
        sheet = xlsx_rows(await downloaded(x.api, x.acme, as_xlsx["id"]))
        assert as_xlsx["rows"] == len(sheet) == len(rows)
        for row, cell in zip(rows, sheet, strict=True):
            assert cell["period_start"] == row["period_start"]
            # A worksheet keeps 15 significant digits, as Excel does.
            if row["forecast"] is None:
                assert cell["forecast"] is None
            else:
                assert cell["forecast"] == pytest.approx(row["forecast"], rel=1e-14)
            assert (cell["recorded_quantity"], cell["model"]) == (row["recorded_quantity"], row["model"])

    with_exports(tenants, scenario)


def test_a_parquet_export_has_the_csvs_rows_with_their_types(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        as_csv = await finished(x.api, x.acme, x.run_id, "forecast", "csv")
        exported = await finished(x.api, x.acme, x.run_id, "forecast", "parquet")
        assert exported["status"] == "ready", exported
        table = pq.read_table(io.BytesIO(await downloaded(x.api, x.acme, exported["id"])))
        holdout = await finished(x.api, x.acme, x.run_id, "holdout", "parquet")
        report = pq.read_table(io.BytesIO(await downloaded(x.api, x.acme, holdout["id"])))
        async with runtime(API) as (work, _):
            found, _cursor = await audit.list_events(work, x.acme, audit.EventFilter(), PageParams(100, None))

        assert exported["rows"] == table.num_rows == as_csv["rows"]
        csv = csv_rows(await downloaded(x.api, x.acme, as_csv["id"]))
        # The same rows; a CSV reads an empty text cell as "", where Parquet keeps the null.
        assert table.to_pylist() == [{k: None if v == "" else v for k, v in row.items()} for row in csv]
        assert table.column("observation_state").null_count == HORIZON * len(SERIES)  # forecast rows
        assert table.schema.field("period_start").type == pa.date32()
        assert table.schema.field("forecast").type == pa.float64()
        assert table.schema.field("item_code").type == pa.string()
        assert holdout["status"] == "ready" and report.num_rows == holdout["rows"] > 0
        assert report.schema.field("decision_lag").type == pa.bool_()
        requested_parquet = [
            e for e in found if e.action == "export.requested" and e.target_id in {exported["id"], holdout["id"]}
        ]
        assert [e.details["format"] for e in requested_parquet] == ["parquet", "parquet"]
        assert ("export.downloaded", exported["id"]) in {(e.action, e.target_id) for e in found}

    with_exports(tenants, scenario)


def test_another_tenant_cannot_download_a_parquet_export(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        exported = await finished(x.api, x.acme, x.run_id, "forecast", "parquet")
        globex = await new_tenant(x.tenants, "globex")

        download = await link(x.api, globex, exported["id"])

        assert (download.status_code, download.json()["code"]) == (404, "export_not_found")

    with_exports(tenants, scenario)


def test_history_used_is_the_cleansed_history(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        exported = await finished(x.api, x.acme, x.run_id, "forecast", "csv")
        rows = csv_rows(await downloaded(x.api, x.acme, exported["id"]))
        corrections = (await forecasting.read_corrections(x.storage, x.acme, x.run_id)).to_pylist()
        corrected = {(r["item_code"], r["period_start"]): r["corrected_quantity"] for r in corrections}

        assert ("A", week(5)) in corrected  # the spike
        for row in rows:
            if row["kind"] != "history":
                continue
            expected = corrected.get((row["item_code"], row["period_start"]), row["recorded_quantity"])
            assert row["quantity_used"] == expected, row
        spike = next(r for r in rows if r["item_code"] == "A" and r["period_start"] == week(5))
        assert spike["recorded_quantity"] == 500 and spike["quantity_used"] < 500

    spiked = history().replace(f"A,{week(5)},14\n".encode(), f"A,{week(5)},500\n".encode())
    assert b",500" in spiked
    with_exports(tenants, scenario, spiked)


def test_the_holdout_report_has_error_and_bias_by_segment_and_lag_against_seasonal_naive(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Exports) -> None:
        exported = await finished(x.api, x.acme, x.run_id, "holdout", "csv")
        rows = csv_rows(await downloaded(x.api, x.acme, exported["id"]))
        scores = await forecasting.read_backtest_scores(x.storage, x.acme, x.run_id)
        holdout = [r for r in scores.to_pylist() if r["window"] == "holdout"]
        chosen = {(r["scope"], r["lag_first"], r["lag_last"]): r for r in holdout if r["model"] == "chosen"}
        naive = {(r["scope"], r["lag_first"], r["lag_last"]): r for r in holdout if r["model"] == "seasonal_naive"}

        assert {(r["scope"], r["lag_first"], r["lag_last"]) for r in rows} == set(chosen)
        assert {"all", "value_a"} <= {r["scope"] for r in rows}
        assert [(r["lag_first"], r["lag_last"]) for r in rows if r["decision_lag"]] == [(2, 3)] * len(
            {r["scope"] for r in rows}
        )
        for row in rows:
            key = (row["scope"], row["lag_first"], row["lag_last"])
            assert row["wape"] == pytest.approx(chosen[key]["wape"], nan_ok=True)
            assert row["bias"] == pytest.approx(chosen[key]["bias"], nan_ok=True)
            assert row["seasonal_naive_wape"] == pytest.approx(naive[key]["wape"], nan_ok=True)
            if row["wape"] is not None and row["seasonal_naive_wape"] is not None:
                assert row["wape_vs_seasonal_naive"] == pytest.approx(row["wape"] - row["seasonal_naive_wape"])
        assert len(rows) == exported["rows"] == holdout_report(scores, (2, 3)).num_rows

        as_xlsx = await finished(x.api, x.acme, x.run_id, "holdout", "xlsx")
        assert as_xlsx["status"] == "ready" and len(xlsx_rows(await downloaded(x.api, x.acme, as_xlsx["id"]))) == len(
            rows
        )

    with_exports(tenants, scenario)


def test_an_xlsx_too_large_for_a_sheet_fails_and_says_why(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(domain, "XLSX_ROWS", 50)  # 3 series × 36 periods do not fit

    async def scenario(x: Exports) -> None:
        failed = await finished(x.api, x.acme, x.run_id, "forecast", "xlsx")
        as_csv = await finished(x.api, x.acme, x.run_id, "forecast", "csv")

        again = await requested(x.api, x.acme, x.run_id, "forecast", "xlsx")

        assert (failed["status"], failed["error_code"], failed["rows"]) == ("failed", "export_too_large", None)
        assert (await link(x.api, x.acme, failed["id"])).json()["code"] == "export_not_ready"
        assert (again.status_code, again.json()["code"]) == (422, "export_too_large")  # and no job starts
        assert as_csv["status"] == "ready"  # CSV has no such limit

    with_exports(tenants, scenario)


def test_an_export_reads_only_the_runs_stored_results(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        await committed(x.acme, b"sku,week,qty\nA," + str(week(1)).encode() + b",999\n")  # a later snapshot
        rows = csv_rows(
            await downloaded(x.api, x.acme, (await finished(x.api, x.acme, x.run_id, "forecast", "csv"))["id"])
        )

        assert (
            next(r for r in rows if r["item_code"] == "A" and r["period_start"] == week(1))["recorded_quantity"] == 14
        )

    with_exports(tenants, scenario)


@pytest.mark.parametrize("kind", ["forecast", "holdout"])
def test_a_run_made_by_an_older_method_is_still_exported(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async def scenario(x: Exports) -> None:
        monkeypatch.setattr(cleansing, "METHOD", "a-later-method")  # the code moves on, the run does not
        run = await forecasting.get_run(x.work, x.acme, x.run_id)
        with pytest.raises(forecasting.RunInputsChanged):
            forecasting.RunSettings.from_configuration(run.configuration)

        export = await finished(x.api, x.acme, x.run_id, kind, "csv")

        assert (export["status"], export["error_code"]) == ("ready", None)
        assert export["rows"] == len(csv_rows(await downloaded(x.api, x.acme, export["id"]))) > 0

    with_exports(tenants, scenario)


def test_asking_twice_gives_one_export(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        first = await finished(x.api, x.acme, x.run_id, "holdout", "csv")
        again = await requested(x.api, x.acme, x.run_id, "holdout", "csv")

        assert (again.status_code, again.json()["id"], again.json()["status"]) == (202, first["id"], "ready")

    with_exports(tenants, scenario)


def test_only_a_completed_run_is_exported(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        snapshot = await committed(x.acme, history(until=29))
        running = uuid.uuid4()
        await runs.register_run(
            x.work, x.acme, running, manifest(snapshot.id, as_of=week(29)), code_version="t", actor=ACTOR
        )

        refused = await requested(x.api, x.acme, running, "forecast", "csv")
        unknown = await requested(x.api, x.acme, uuid.uuid4(), "forecast", "csv")
        invalid = await requested(x.api, x.acme, x.run_id, "forecast", "json")

        assert (refused.status_code, refused.json()["code"]) == (409, "run_not_completed")
        assert (unknown.status_code, unknown.json()["code"]) == (404, "run_not_found")
        assert invalid.status_code == 422

    with_exports(tenants, scenario)


def test_another_tenant_can_neither_see_nor_download_an_export(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        exported = await finished(x.api, x.acme, x.run_id, "holdout", "csv")
        globex = await new_tenant(x.tenants, "globex")

        read = await x.api.http.get(f"/v1/exports/{exported['id']}", headers=x.api.caller(globex, VIEWER))
        download = await link(x.api, globex, exported["id"])
        request = await requested(x.api, globex, x.run_id, "holdout", "csv")

        assert [read.status_code, download.status_code, request.status_code] == [404, 404, 404]
        assert (read.json()["code"], request.json()["code"]) == ("export_not_found", "run_not_found")

    with_exports(tenants, scenario)


def test_the_download_link_lasts_60_seconds_and_the_export_7_days(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        exported = await finished(x.api, x.acme, x.run_id, "holdout", "csv")
        response = await link(x.api, x.acme, exported["id"])
        created = date.fromisoformat(exported["created_at"][:10])

        assert "X-Amz-Expires=60" in response.headers["Location"]
        assert response.headers["Cache-Control"] == "no-store"
        assert (date.fromisoformat(exported["expires_at"][:10]) - created).days == 7
        async with x.work.transaction(x.acme) as connection:  # a week later
            await connection.execute(
                text(
                    "UPDATE forecasting.exports SET created_at = created_at - interval '8 days',"
                    " finished_at = finished_at - interval '8 days', expires_at = expires_at - interval '8 days'"
                    " WHERE id = :id"
                ),
                {"id": exported["id"]},
            )
        expired = await link(x.api, x.acme, exported["id"])
        anew = await requested(x.api, x.acme, x.run_id, "holdout", "csv")

        assert (expired.status_code, expired.json()["code"]) == (410, "export_expired")
        assert anew.status_code == 202 and anew.json()["id"] != exported["id"]

    with_exports(tenants, scenario)


def test_requests_and_downloads_are_audited(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Exports) -> None:
        exported = await finished(x.api, x.acme, x.run_id, "holdout", "csv")
        await downloaded(x.api, x.acme, exported["id"])
        async with runtime(API) as (work, _):
            found, _cursor = await audit.list_events(work, x.acme, audit.EventFilter(), PageParams(100, None))
        about = [(e.action, e.target_type) for e in found if e.target_id == exported["id"]]

        assert sorted(about) == [
            ("export.completed", "export"),
            ("export.downloaded", "export"),
            ("export.requested", "export"),
        ]

    with_exports(tenants, scenario)


def test_an_export_that_fails_otherwise_says_so_and_names_no_internal_error(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object) -> None:
        raise ApplicationError("the store refused", type="ClientError", non_retryable=True)

    monkeypatch.setattr(export_activities, "make_export", broken)

    async def scenario(x: Exports) -> None:
        failed = await finished(x.api, x.acme, x.run_id, "holdout", "csv")
        again = await requested(x.api, x.acme, x.run_id, "holdout", "csv")
        async with runtime(API) as (work, _):
            found, _cursor = await audit.list_events(work, x.acme, audit.EventFilter(), PageParams(100, None))

        assert (failed["status"], failed["error_code"]) == ("failed", "export_failed")
        assert again.status_code == 202 and again.json()["id"] != failed["id"]  # asking again tries again
        assert ("export.failed", failed["id"]) in {(e.action, e.target_id) for e in found}

    with_exports(tenants, scenario)


def test_an_export_whose_start_was_lost_starts_when_asked_again(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = router.start_export
    calls: list[str] = []

    async def lost_once(*args: Any, **kwargs: Any) -> None:
        calls.append("start")
        if len(calls) == 1:
            raise WorkflowsUnavailable("background work cannot be started now; try again")
        await real(*args, **kwargs)

    monkeypatch.setattr(router, "start_export", lost_once)

    async def scenario(x: Exports) -> None:
        lost = await requested(x.api, x.acme, x.run_id, "holdout", "csv")
        made = await finished(x.api, x.acme, x.run_id, "holdout", "csv")
        async with x.work.transaction(x.acme) as connection:
            count = (await connection.execute(text("SELECT count(*) FROM forecasting.exports"))).scalar_one()

        assert (lost.status_code, lost.json()["code"]) == (503, "workflows_unavailable")
        assert (made["status"], count, len(calls)) == ("ready", 1, 2)  # the same export, started the second time

    with_exports(tenants, scenario)
