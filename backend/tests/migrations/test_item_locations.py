"""Item-locations loaded from a file (issue #454), on a migrated throwaway database and the local stack: the upload,
the versions a load makes, codes master data lacks, what a forecast run uses, and tenant isolation.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from test_data_quality import staged
from test_demand_snapshots import committed as demand
from test_ingestion import ACTOR, new_tenant, runtime
from test_inventory_policies import computed, own, policies, registered, sales, save
from test_master_data_commit import commit, committed, events, items
from test_placeholders import entities, item, load, set_severity
from test_segments import BY_CUSTOMER
from test_series_profiles import run
from test_upload_routes import Api, ingested, uploaded, with_api

from horizon.core.db_roles import API, WORKER
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog import api as catalog
from horizon.modules.catalog.application import master_data
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.inventory import api as inventory

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
ITEM_LOCATIONS = ingestion.ColumnMapping(
    dataset="item_locations",
    columns={
        "item_code": "sku",
        "location_code": "site",
        "lead_time_days": "lead",
        "lead_time_deviation_days": "varies",
        "review_days": "review",
    },
)
DAYS = ("lead_time_days", "lead_time_deviation_days", "review_days")


def lines(*rows: str) -> bytes:
    """A whole file: item, location, lead time, its deviation, review period."""
    return "\n".join(["sku,site,lead,varies,review", *rows, ""]).encode()


async def load_lines(context: TenantContext, *rows: str) -> ingestion.Batch:
    return await committed(context, lines(*rows), ITEM_LOCATIONS)


async def versions(context: TenantContext) -> list[dict[str, Any]]:
    statement = text("SELECT * FROM catalog.item_locations ORDER BY item_code, location_code, valid_from")
    async with runtime(WORKER) as (work, _), work.transaction(context) as connection:
        return [dict(row) for row in (await connection.execute(statement)).mappings()]


def told(rows: list[dict[str, Any]]) -> list[tuple[object, ...]]:
    return [(row["item_code"], *(row[name] for name in DAYS), row["active"], row["batch_id"]) for row in rows]


async def as_of(context: TenantContext, before: datetime) -> dict[str, float | None]:
    """The lead time of each item, as a run registered at `before` reads it."""
    async with runtime(WORKER) as (work, _):
        table = await catalog.read_item_locations(work, context, before=before)
    return {row["item_code"]: row["lead_time_days"] for row in table.to_pylist()}


def test_a_file_of_item_locations_is_uploaded_mapped_checked_and_committed(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, lines("A,L1,10,2,7", "A,L2,3.5,,"))
        batch = await ingested(api, acme, upload["id"], ITEM_LOCATIONS)

        assert (batch["status"], batch["snapshot_id"]) == ("committed", None)
        made = uuid.UUID(batch["id"])
        assert told(await versions(acme)) == [("A", 10, 2, 7, True, made), ("A", 3.5, None, None, True, made)]
        (event,) = await events(acme)
        assert (event.target_id, event.details) == (batch["id"], {"item_locations": 2, "deactivated": 0})

    with_api(scenario)


def test_a_full_load_keeps_every_version(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await load_lines(acme, "A,L1,10,2,7", "B,L1,5,,", "C,L1,8,,")
        second = await load_lines(acme, "A,L1,12,2,7", "C,L1,8,,")  # A changed, B left out, C as it was
        third = await load_lines(acme, "A,L1,12,2,7", "B,L1,5,,", "C,L1,8,,")

        rows = await versions(acme)
        assert told(rows) == [
            ("A", 10, 2, 7, True, first.id),
            ("A", 12, 2, 7, True, second.id),
            ("B", 5, None, None, True, first.id),
            ("B", 5, None, None, False, second.id),
            ("B", 5, None, None, True, third.id),
            ("C", 8, None, None, True, first.id),
        ]
        times = {batch: {row["valid_from"] for row in rows if row["batch_id"] == batch.id} for batch in (first, second)}
        (one,), (two,) = times.values()  # one time for all the versions of a load
        assert await as_of(acme, one) == {}
        assert await as_of(acme, two) == {"A": 10, "B": 5, "C": 8}
        assert await as_of(acme, two + timedelta(microseconds=1)) == {"A": 12, "C": 8}

    asyncio.run(scenario())


def test_a_repeated_commit_changes_nothing(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise ConnectionError

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        batch = await staged(acme, lines("A,L1,10,,"), ITEM_LOCATIONS)
        async with runtime(WORKER) as (work, storage):
            await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
        with monkeypatch.context() as patch:
            patch.setattr(master_data, "record", broken)  # the last write of the load
            with pytest.raises(ConnectionError):
                await commit(acme, batch.id)
        assert await versions(acme) == []

        done = await commit(acme, batch.id)
        assert done.status is ingestion.BatchStatus.COMMITTED
        before = await versions(acme)
        assert await commit(acme, batch.id) == done
        assert await versions(acme) == before and len(before) == len(await events(acme)) == 1

    asyncio.run(scenario())


def test_a_read_waits_for_the_load_that_is_running(migrated: str, tenants: list[TenantContext]) -> None:
    """Its versions may be from before the run: without the wait, a retry of the run's step would find other ones."""

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(WORKER) as (work, _):
            async with work.transaction(acme) as connection:
                await catalog.lock_master_data_in(connection, acme, "item_locations")
                now = (await connection.execute(text("SELECT clock_timestamp()"))).scalar_one()
                reading = asyncio.create_task(catalog.read_item_locations(work, acme, before=now))
                done, _ = await asyncio.wait({reading}, timeout=0.5)
                assert not done
            assert (await asyncio.wait_for(reading, 10)).num_rows == 0

    asyncio.run(scenario())


def test_an_unknown_code_warns_and_gets_a_placeholder(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await committed(acme, items(("A", "Anvil")))
        batch = await load_lines(acme, "A,L1,10,,", "B,L1,5,,")  # no location is loaded: L1 is not checked
        async with runtime(API) as (work, _):
            _, report = await ingestion.get_report(work, acme, batch.id)

        found = [(f.rule, f.column, f.severity.value, f.count, f.first_rows) for f in report.findings]
        assert found == [("unknown_code", "item_code", "warning", 1, (1,))]
        assert await entities(acme) == {"A": (False, True), "B": (True, True)}
        assert await entities(acme, "locations", "location_code") == {}
        assert [row["item_code"] for row in await versions(acme)] == ["A", "B"]
        (event,) = [event for event in await events(acme) if event.target_id == str(batch.id)]
        assert event.details == {"item_locations": 2, "deactivated": 0, "placeholders_items": 1}

    asyncio.run(scenario())


def test_an_unknown_code_is_quarantined_when_the_tenant_blocks_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        await load(acme, "locations", {"location_code": "L1", "name": "One", "location_type": "dc"})
        await set_severity(acme, ingestion.Severity.BLOCKING)
        batch = await staged(acme, lines("A,L1,10,,", "A,L9,5,,"), ITEM_LOCATIONS)
        async with runtime(WORKER) as (work, storage):
            batch = await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
        assert batch.status is ingestion.BatchStatus.QUARANTINED
        assert (await commit(acme, batch.id)).status is ingestion.BatchStatus.QUARANTINED
        assert await versions(acme) == []
        assert await entities(acme, "locations", "location_code") == {"L1": (False, True)}

    asyncio.run(scenario())


def test_a_run_uses_the_master_data_it_was_registered_with(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await demand(acme, sales(), BY_CUSTOMER)
        await save(acme, [own("B", "L1", lead_time_days=3)], lead_time_days=5)
        await load_lines(acme, "A,L1,10,2,", "B,L1,9,,14")
        before = await registered(work, acme, snapshot)
        first = await computed(work, storage, acme, before)

        def lead(rows: dict[str, dict[str, Any]]) -> dict[str, tuple[float, str]]:
            return {code: (row["lead_time_days"], row["lead_time_basis"]) for code, row in rows.items()}

        assert lead(first) == {"A": (10, "master_data"), "B": (3, "item_location"), "C": (5, "default")}
        assert (first["B"]["review_days"], first["B"]["review_basis"]) == (14, "master_data")
        assert (first["A"]["review_days"], first["A"]["review_basis"]) == (7, "standard")

        await load_lines(acme, "C,L2,6,,")  # a later file, without A and B
        assert await inventory.compute_levels(work, storage, acme, before) == [inventory.POLICIES]
        assert await policies(storage, acme, before) == first

        then = await computed(work, storage, acme, await registered(work, acme, snapshot))
        assert lead(then) == {"A": (5, "default"), "B": (3, "item_location"), "C": (6, "master_data")}

    run(tenants, scenario)


def test_another_tenant_neither_reads_nor_writes_item_locations(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await load_lines(acme, "A,L1,10,,")
        await load_lines(globex, "Z,L1,4,,")  # a full load of one tenant leaves the other alone
        assert [(row["item_code"], row["active"]) for row in await versions(acme)] == [("A", True)]
        assert [(row["item_code"], row["active"]) for row in await versions(globex)] == [("Z", True)]

        worker = await connect(WORKER, migrated)
        try:
            assert await worker.fetchval("SELECT count(*) FROM catalog.item_locations") == 0  # no tenant set
            await worker.execute("SELECT set_config('app.tenant_id', $1, false)", str(globex.tenant_id))
            theirs = "SELECT count(*) FROM catalog.item_locations WHERE tenant_id = $1"
            assert await worker.fetchval(theirs, acme.tenant_id) == 0
            insert = (
                "INSERT INTO catalog.item_locations (tenant_id, item_code, location_code, valid_from, active, batch_id)"
                " VALUES ($1, 'X', 'L1', now(), true, gen_random_uuid())"
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await worker.execute(insert, acme.tenant_id)
            for statement in ("UPDATE catalog.item_locations SET active = false", "DELETE FROM catalog.item_locations"):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await worker.execute(statement)
        finally:
            await worker.close()

    asyncio.run(scenario())
