"""The stock balances in ClickHouse (issue #489): the last day of an inventory snapshot, loaded when it is committed or
with a forecast run, and deleted once newer ones replaced it. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from test_backtest_runs import week
from test_clickhouse_projections import Loading, with_loading
from test_ingestion import runtime
from test_inventory_snapshots import SMALL, committed
from test_projection_retention import LATER, events, prune, with_retention
from test_snapshot_rows import stage_result, staged
from test_upload_routes import Api, ingested, uploaded

from horizon.core.clickhouse import UNREACHABLE, ClickHouse, ClickHouseError, provision_tenant
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.db_roles import WORKER
from horizon.core.platform.object_storage import ObjectStorageError
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.application.retention import Pruned
from horizon.modules.forecasting.domain.retention import GRACE
from horizon.modules.ingestion import api as ingestion

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

BALANCES = "SELECT count() AS n FROM inventory_balances WHERE snapshot_id = {s:UUID}"
LISTED = "SELECT count() AS n FROM inventory_balance_snapshots WHERE snapshot_id = {s:UUID}"


def stock(*rows: tuple[str, str, date, int]) -> bytes:
    """(item, location, day, on hand)."""
    return ("sku,branch,week,qty\n" + "".join(f"{','.join(map(str, row))}\n" for row in rows)).encode()


async def load(x: Loading, snapshot: ingestion.InventorySnapshot) -> int:
    s = x.serving
    return await ingestion.load_balances(x.storage, s.clickhouse, s.identities, x.acme, snapshot)


async def held(x: Loading, snapshot: ingestion.InventorySnapshot) -> tuple[int, int]:
    """The balances ClickHouse holds of the snapshot, and whether it is listed."""
    return await x.rows(BALANCES, {"s": snapshot.id}), await x.rows(LISTED, {"s": snapshot.id})


async def balances(x: Loading, snapshot: ingestion.InventorySnapshot) -> list[tuple[Any, ...]]:
    rows = await x.serving.clickhouse.query(
        await x.serving.identities.reader(x.acme.tenant_id),
        "SELECT snapshot_date, item_code, location_code, on_hand, in_transit FROM inventory_balances "
        "WHERE snapshot_id = {s:UUID} ORDER BY item_code, location_code",
        {"s": snapshot.id},
    )
    return [tuple(row.values()) for row in rows]


def test_only_the_last_day_of_a_snapshot_is_loaded(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading) -> None:
        first, last = week(0), week(1)  # of one month, so of one file
        snapshot = await committed(
            x.acme, stock(("A", "L1", first, 9), ("GONE", "L1", first, 7), ("A", "L1", last, 5), ("B", "L2", last, 0))
        )
        assert await load(x, snapshot) == 2
        day = last.isoformat()
        assert await balances(x, snapshot) == [(day, "A", "L1", 5, None), (day, "B", "L2", 0, None)]
        assert await load(x, snapshot) == 0  # listed: nothing is sent
        assert await held(x, snapshot) == (2, 1)

    with_loading(tenants, scenario)


def test_a_snapshot_is_listed_only_once_its_rows_are_all_there(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(x: Loading) -> None:
        snapshot = await committed(x.acme, stock(("A", "L1", week(0), 9)))
        real = ClickHouse.insert

        async def lost_answer(self: ClickHouse, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            await real(self, *args, **kwargs)
            raise ClickHouseError(UNREACHABLE, "ReadTimeout")

        with monkeypatch.context() as broken:
            broken.setattr(ClickHouse, "insert", lost_answer)
            with pytest.raises(ClickHouseError):
                await load(x, snapshot)
        assert await held(x, snapshot) == (1, 0)
        assert await load(x, snapshot) == 1  # the row is not sent again
        assert await held(x, snapshot) == (1, 1)

        async def nothing(self: ClickHouse, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            return None

        later = await committed(x.acme, stock(("A", "L1", week(1), 9)))
        with monkeypatch.context() as broken:
            broken.setattr(ClickHouse, "insert", nothing)
            with pytest.raises(ProjectionMismatch):
                await load(x, later)
        assert await held(x, later) == (0, 0)

    with_loading(tenants, scenario)


def test_a_run_loads_the_newest_balances_and_does_not_wait_for_them(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(x: Loading) -> None:
        old = await committed(x.acme, stock(("A", "L1", week(0), 9)))
        newest = await committed(x.acme, stock(("A", "L1", week(1), 8)))
        run_id = await x.completed_run()
        real = ingestion.load_newest_balances

        failures = [ClickHouseError(UNREACHABLE, "ConnectError"), ObjectStorageError("the file cannot be read")]

        async def fails(*args: Any) -> int:  # noqa: ANN401
            raise failures.pop()

        monkeypatch.setattr(ingestion, "load_newest_balances", fails)
        first = await x.project(run_id)  # the run is loaded all the same
        assert await x.project(run_id) == first and not failures
        assert first.forecast_rows > 0 and await held(x, newest) == (0, 0)

        monkeypatch.setattr(ingestion, "load_newest_balances", real)
        assert await x.project(run_id) == first  # loaded again: the balances that were missing
        assert (await held(x, old), await held(x, newest)) == ((0, 0), (1, 1))

    with_loading(tenants, scenario)


async def told(work: UnitOfWork, context: TenantContext) -> list[dict[str, str]]:
    async with work.transaction(context) as connection:
        found = await connection.execute(
            text("SELECT payload FROM core.outbox WHERE topic = :topic ORDER BY created_at, event_id"),
            {"topic": ingestion.BALANCES_LOADED_TOPIC},
        )
        return list(found.scalars())


def test_a_loaded_snapshot_is_told_once(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(x: Loading) -> None:
        async def load_newest() -> int:
            s = x.serving
            return await ingestion.load_newest_balances(x.work, x.storage, s.clickhouse, s.identities, x.acme)

        snapshot = await committed(x.acme, stock(("A", "L1", week(0), 9), ("A", "L1", week(1), 8)))
        event = {"snapshot_id": str(snapshot.id), "last_day": week(1).isoformat()}
        assert await load(x, snapshot) == 1  # and the worker stops before it tells
        assert await told(x.work, x.acme) == []
        assert await load_newest() == 0  # nothing is left to load, and it is told all the same
        assert await told(x.work, x.acme) == [event]
        assert await load_newest() == 0
        assert await told(x.work, x.acme) == [event]

    with_loading(tenants, scenario)


def test_a_committed_upload_has_its_balances_loaded(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api, client: Any, acme: TenantContext, s: Any) -> None:  # noqa: ANN401
        upload = await uploaded(api, acme, stock(("A", "L1", week(0), 9), ("B", "L1", week(0), 3)))
        batch = await ingested(api, acme, upload["id"], SMALL)
        assert await stage_result(client, acme, upload["id"]) == "committed"
        params = {"s": uuid.UUID(batch["snapshot_id"])}
        assert [await s.count(acme.tenant_id, sql, params) for sql in (BALANCES, LISTED)] == [2, 1]
        async with runtime(WORKER) as (work, _):
            assert await told(work, acme) == [{"snapshot_id": batch["snapshot_id"], "last_day": week(0).isoformat()}]

    staged(tenants, scenario, provisioned=True)


def test_another_tenant_reads_no_balances(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading) -> None:
        snapshot = await committed(x.acme, stock(("A", "L1", week(0), 9)))
        await load(x, snapshot)
        globex = await x.serving.tenant()
        for sql in (BALANCES, LISTED):
            assert await x.serving.count(x.acme.tenant_id, sql, {"s": snapshot.id}) == 1
            assert await x.serving.count(globex, sql, {"s": snapshot.id}) == 0

    with_loading(tenants, scenario)


def test_replaced_balances_go_after_the_grace_and_the_newest_loaded_stay(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        first, second, third = [
            await committed(x.acme, stock(("A", "L1", week(number), 9), ("B", "L1", week(number), 1)))
            for number in range(3)
        ]
        await load(x, first)
        await load(x, second)  # the load of the third failed
        other = await _of_another_tenant(x)
        now = datetime.now(UTC)

        assert await prune(x, now + GRACE - timedelta(hours=1)) == Pruned(0, 0, 0)
        assert await prune(x, now + LATER) == Pruned(0, 0, 0, 1)
        assert [await held(x, one) for one in (first, second)] == [(0, 0), (2, 1)]

        await load(x, third)
        assert await prune(x, now + LATER) == Pruned(0, 0, 0, 1)
        assert await prune(x, now + LATER) == Pruned(0, 0, 0)
        assert [await held(x, one) for one in (second, third)] == [(0, 0), (2, 1)]
        gone = {"runs": 0, "snapshots": 0, "history_files": 0, "balances": 1}
        assert await events(api, x, "projection.pruned") == [gone, gone]
        assert await other() == 1

    with_retention(tenants, scenario)


async def _of_another_tenant(x: Loading) -> Any:  # noqa: ANN401
    """Balances of another tenant, as old, and what counts them."""
    s, globex = x.serving, uuid.uuid4()
    await provision_tenant(s.clickhouse, s.admin, s.identities, globex)
    snapshot = uuid.UUID("0197f2f4-0000-7000-8000-000000000489")
    for table in ("inventory_balances", "inventory_balance_snapshots"):
        await s.clickhouse.execute(
            await s.identities.batch(globex),
            f"INSERT INTO {table} (tenant_id, snapshot_id) VALUES ({{t:UUID}}, {{s:UUID}})",  # noqa: S608 - constants
            {"t": globex, "s": snapshot},
        )

    async def count() -> int:
        return int(await s.count(globex, BALANCES, {"s": snapshot}))

    return count
