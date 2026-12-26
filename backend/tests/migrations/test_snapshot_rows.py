"""Browsing a committed demand snapshot (issue #393), on throwaway ClickHouse and PostgreSQL databases: its history is
loaded into ClickHouse at commit, without a forecast run, and the API pages through its rows. Run `make up` first,
then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
import pytest
from temporalio.worker import Worker
from test_backtest_runs import history, week
from test_clickhouse_projections import serving
from test_data_quality import SMALL
from test_demand_snapshots import committed
from test_forecast_runs import ACTOR, manifest, produced
from test_ingestion import _Resources, grants, new_tenant, runtime
from test_upload_routes import VIEWER, Api, HeaderIdentity, ingested, uploaded

from horizon.core.clickhouse import UNREACHABLE, ClickHouse, ClickHouseError, provision_retention, provision_tenant
from horizon.core.db_roles import WORKER
from horizon.core.http.pagination import encode_cursor, query_digest
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.api import create_app
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application import runs
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.infrastructure import serving_reads

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


@dataclass
class Browse:
    api: Api
    acme: TenantContext
    work: Any
    storage: Any
    serving: Any
    snapshot: ingestion.DemandSnapshot
    tenants: list[TenantContext]

    async def load(self, snapshot: ingestion.DemandSnapshot | None = None) -> ingestion.LoadedHistory:
        s = self.serving
        return await ingestion.load_history(
            self.storage, s.clickhouse, s.identities, self.acme, snapshot or self.snapshot
        )

    async def get(
        self, snapshot_id: uuid.UUID | None = None, tenant: TenantContext | None = None, **params: str
    ) -> httpx.Response:
        path = f"/v1/demand-snapshots/{snapshot_id or self.snapshot.id}/rows"
        headers = self.api.caller(tenant or self.acme, VIEWER)
        return await self.api.http.get(path, headers=headers, params=params)

    async def every_page(self, limit: int, **params: str) -> list[list[dict[str, Any]]]:
        pages, cursor = [], None
        while True:
            more = {} if cursor is None else {"cursor": cursor}
            response = await self.get(limit=str(limit), **more, **params)
            assert response.status_code == 200, response.text
            pages.append(response.json()["items"])
            cursor = response.json()["next_cursor"]
            if cursor is None:
                return pages


@asynccontextmanager
async def _api() -> AsyncIterator[Api]:
    app = create_app(load_settings())
    app.add_middleware(HeaderIdentity)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
    ):
        yield Api(http, app)


def browsing(tenants: list[TenantContext], scenario: Callable[[Browse], Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        async with serving() as s, runtime(WORKER) as (work, storage), _api() as api:
            await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
            await scenario(Browse(api, acme, work, storage, s, snapshot, tenants))

    asyncio.run(main())


def key(row: dict[str, Any]) -> tuple[str, str]:
    return row["keys"]["item_code"], row["period_start"]


def uploaded_rows() -> dict[tuple[str, str], float]:
    lines = [line.split(",") for line in history().decode().split()[1:]]
    return {(sku, period): float(quantity) for sku, period, quantity in lines}


# ---- the pages ----------------------------------------------------------------------------------------------- #


@pytest.mark.parametrize("limit", [1, 7, 1000])
def test_pages_hold_every_row_of_the_snapshot_once_newest_month_first(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], limit: int
) -> None:
    async def scenario(b: Browse) -> None:
        await b.load()

        pages = await b.every_page(limit)
        rows = [row for page in pages for row in page]

        assert all(len(page) == limit for page in pages[:-1])
        assert {key(row): row["quantity"] for row in rows} == uploaded_rows()
        assert len(rows) == len(uploaded_rows())
        assert {row["observation_state"] for row in rows} == {"observed"}
        months = [row["period_start"][:7] for row in rows]
        assert months == sorted(months, reverse=True) and len(set(months)) > 1
        for month in set(months):  # within a month, each series' periods are together and in order
            shown = [key(row) for row in rows if row["period_start"].startswith(month)]
            series = list(dict.fromkeys(item for item, _ in shown))
            assert shown == [one for item in series for one in sorted(shown) if one[0] == item]

    browsing(tenants, scenario)


def test_a_search_finds_a_code_in_every_month_across_pages(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(b: Browse) -> None:
        await b.load()

        found = [key(row) for page in await b.every_page(4, search="c") for row in page]
        nothing = await b.get(search="%")
        first = (await b.get(limit="4", search="c")).json()["next_cursor"]
        other = await b.get(limit="4", search="a", cursor=first)

        assert sorted(found) == sorted(one for one in uploaded_rows() if one[0] == "C")
        assert nothing.json() == {"items": [], "next_cursor": None}
        assert other.status_code == 400 and other.json()["code"] == "invalid_cursor"

    browsing(tenants, scenario)


def test_an_earlier_snapshot_keeps_its_own_rows(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(b: Browse) -> None:
        later = await committed(b.acme, f"sku,week,qty\nA,{week(0)},99\n".encode())  # rewrites one month
        await b.load()
        await b.load(later)

        async def first_week(snapshot: ingestion.DemandSnapshot) -> dict[tuple[str, str], float]:
            rows = (await b.get(snapshot.id, limit="1000")).json()["items"]
            assert len(rows) == snapshot.rows
            return {key(row): row["quantity"] for row in rows if row["period_start"] == week(0).isoformat()}

        assert (await first_week(b.snapshot))[("A", week(0).isoformat())] == 10
        assert (await first_week(later))[("A", week(0).isoformat())] == 99

    browsing(tenants, scenario)


def test_a_snapshot_that_is_not_loaded_says_so(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(b: Browse) -> None:
        response = await b.get()

        assert response.status_code == 409
        assert response.json()["code"] == "snapshot_not_projected"

    browsing(tenants, scenario)


def test_another_tenants_snapshot_is_not_found(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(b: Browse) -> None:
        await b.load()
        globex = await new_tenant(b.tenants, "globex")
        s = b.serving
        await provision_tenant(s.clickhouse, s.admin, s.identities, globex.tenant_id)

        theirs = await b.get(tenant=globex)
        unknown = await b.get(uuid.uuid4(), tenant=globex)

        assert theirs.status_code == unknown.status_code == 404
        assert theirs.json()["code"] == unknown.json()["code"] == "demand_snapshot_not_found"

    browsing(tenants, scenario)


def test_a_snapshot_whose_rows_are_being_deleted_is_not_shown_in_part(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention unlists the snapshot, then deletes its rows, while a page is read."""

    async def scenario(b: Browse) -> None:
        await b.load()
        s = b.serving
        await provision_retention(s.clickhouse, s.admin, s.identities)
        retention = await s.identities.retention(s.clickhouse.database)
        real = serving_reads.rows

        async def overtaken(*args: Any) -> Any:  # noqa: ANN401
            for table in ("snapshot_files", "demand_history"):
                sql = f"DELETE FROM {table} WHERE tenant_id = {{tenant:UUID}}"  # noqa: S608
                await s.clickhouse.execute(retention, sql, {"tenant": b.acme.tenant_id})
            return await real(*args)

        monkeypatch.setattr(serving_reads, "rows", overtaken)
        response = await b.get(limit="1000")

        assert response.status_code == 409 and response.json()["code"] == "snapshot_not_projected"

    browsing(tenants, scenario)


def test_a_search_reads_a_group_of_files_at_a_time(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(b: Browse) -> None:
        await b.load()
        monkeypatch.setattr("horizon.modules.ingestion.application.serving.SEARCHED_AT_ONCE", 1)
        groups: list[int] = []
        real = serving_reads.rows

        async def counted(serving_: Any, context: Any, sources: list[str], *args: Any) -> Any:  # noqa: ANN401
            groups.append(len(sources))
            return await real(serving_, context, sources, *args)

        monkeypatch.setattr(serving_reads, "rows", counted)
        found = [key(row) for page in await b.every_page(4, search="c") for row in page]

        assert sorted(found) == sorted(one for one in uploaded_rows() if one[0] == "C")
        assert len(groups) > 1 and max(groups) < len(b.snapshot.files)

    browsing(tenants, scenario)


def test_a_cursor_with_a_date_clickhouse_does_not_have_is_refused(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(b: Browse) -> None:
        await b.load()
        query = query_digest("demand-snapshot-rows", str(b.snapshot.id), "")

        response = await b.get(cursor=encode_cursor(query, [0, 1, date(9999, 12, 31)]))

        assert response.status_code == 400 and response.json()["code"] == "invalid_cursor"

    browsing(tenants, scenario)


# ---- the load ------------------------------------------------------------------------------------------------ #


def test_a_run_sends_no_file_that_the_commit_already_loaded(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(b: Browse) -> None:
        first = await b.load()
        sent: list[str] = []
        real = ClickHouse.insert

        async def recorded(self: ClickHouse, who: Any, sql: str, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            sent.append(sql.split("(")[0].strip())
            await real(self, who, sql, *args, **kwargs)

        monkeypatch.setattr(ClickHouse, "insert", recorded)
        again = await b.load()
        run_id, digest = await produced(b.work, b.storage, b.acme, manifest(b.snapshot.id))
        await runs.complete_run(b.work, b.acme, run_id, digest, actor=ACTOR)
        s = b.serving
        loaded = await forecasting.project_run(b.work, b.storage, s.clickhouse, s.identities, b.acme, run_id)

        assert first == again == ingestion.LoadedHistory(len(b.snapshot.files), b.snapshot.rows)
        assert set(sent) == {"INSERT INTO forecast", "INSERT INTO forecast_errors_by_code"}
        assert loaded.history_rows == b.snapshot.rows
        stored = await s.count(b.acme.tenant_id, "SELECT count() AS n FROM demand_history")
        assert stored == b.snapshot.rows

    browsing(tenants, scenario)


def test_a_load_that_failed_part_way_goes_on_with_the_missing_files(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(b: Browse) -> None:
        real = ClickHouse.insert
        sent: list[str] = []

        async def breaks_after_two(self: ClickHouse, who: Any, sql: str, data: Any, params: Any, *args: Any) -> None:  # noqa: ANN401
            if len(sent) == 2:
                raise ClickHouseError(UNREACHABLE, "ConnectError")
            sent.append(params["source"])
            await real(self, who, sql, data, params, *args)

        async def recorded(self: ClickHouse, who: Any, sql: str, data: Any, params: Any, *args: Any) -> None:  # noqa: ANN401
            sent.append(params["source"])
            await real(self, who, sql, data, params, *args)

        monkeypatch.setattr(ClickHouse, "insert", breaks_after_two)
        with pytest.raises(ClickHouseError):
            await b.load()
        assert (await b.get()).status_code == 409  # some rows are there, and none is shown
        monkeypatch.setattr(ClickHouse, "insert", recorded)
        await b.load()

        assert sorted(sent) == sorted(file.file.sha256 for file in b.snapshot.files)  # each once
        assert len((await b.get(limit="1000")).json()["items"]) == b.snapshot.rows

    browsing(tenants, scenario)


def staged(
    tenants: list[TenantContext], scenario: Callable[[Api, Any, TenantContext, Any], Awaitable[None]], provisioned: bool
) -> None:
    """The API with the workers of the ingest and projection queues, both with ClickHouse."""

    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        client = await connect(load_settings())
        async with serving() as s, runtime(WORKER) as (work, storage), _api() as api:
            if provisioned:
                await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
            resources = _Resources(work, storage, s.clickhouse, s.identities)
            interceptors = [TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))]
            async with (
                Worker(
                    client,
                    task_queue=ingestion.INGEST_TASK_QUEUE,
                    workflows=list(ingestion.WORKFLOWS),
                    activities=list(ingestion.worker_activities(resources)),
                    interceptors=interceptors,
                ),
                Worker(
                    client,
                    task_queue=forecasting.PROJECTION_TASK_QUEUE,
                    activities=list(ingestion.projection_activities(resources)),
                    interceptors=interceptors,
                ),
            ):
                await scenario(api, client, acme, s)

    asyncio.run(main())


async def stage_result(client: Any, tenant: TenantContext, upload_id: str) -> str:  # noqa: ANN401
    handle = client.get_workflow_handle(workflow_id(str(tenant.tenant_id), "upload-stage", upload_id))
    return str(await asyncio.wait_for(handle.result(), timeout=60))


def test_a_committed_upload_is_browsable_without_a_forecast_run(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api, client: Any, acme: TenantContext, _: Any) -> None:  # noqa: ANN401
        upload = await uploaded(api, acme, history())
        batch = await ingested(api, acme, upload["id"], SMALL)
        assert await stage_result(client, acme, upload["id"]) == "committed"

        url = f"/v1/demand-snapshots/{batch['snapshot_id']}/rows"
        response = await api.http.get(url, params={"limit": "1000"}, headers=api.caller(acme, VIEWER))

        assert response.status_code == 200, response.text
        assert {key(row): row["quantity"] for row in response.json()["items"]} == uploaded_rows()

    staged(tenants, scenario, provisioned=True)


def test_a_failed_load_leaves_the_batch_committed(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api, client: Any, acme: TenantContext, s: Any) -> None:  # noqa: ANN401
        upload = await uploaded(api, acme, history())
        batch = await ingested(api, acme, upload["id"], SMALL)

        # the tenant has no ClickHouse users: the load cannot sign in, and is not retried
        assert await stage_result(client, acme, upload["id"]) == "committed"

        read = await api.http.get(f"/v1/batches/{batch['id']}", headers=api.caller(acme, VIEWER))
        assert read.json()["status"] == "committed" and read.json()["snapshot_id"] is not None
        await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
        url = f"/v1/demand-snapshots/{batch['snapshot_id']}/rows"
        assert (await api.http.get(url, headers=api.caller(acme, VIEWER))).status_code == 409

    staged(tenants, scenario, provisioned=False)
