"""Master data batches committed into the catalog (issue #216), on a migrated throwaway database and the local
stack: the current rows, their history, full loads, loads that commit at once, retries and tenant isolation.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from test_data_quality import staged
from test_ingestion import ACTOR, new_tenant, runtime
from test_upload_routes import Api, ingested, uploaded, with_api

from horizon.core.db_roles import API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.catalog import api as catalog
from horizon.modules.catalog.application import master_data
from horizon.modules.catalog.infrastructure import master_tables
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.application.snapshots import commit_batch

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
ITEMS = ingestion.ColumnMapping(
    dataset="items",
    columns={"item_code": "sku", "description": "name", "uom": "unit", "lifecycle_status": "status"},
)


def items(*rows: tuple[str, str]) -> bytes:
    """A whole item file: (code, description)."""
    return ("sku,name,unit,status\n" + "".join(f"{code},{name},UN,active\n" for code, name in rows)).encode()


async def validated(context: TenantContext, body: bytes, mapping: ingestion.ColumnMapping = ITEMS) -> ingestion.Batch:
    """A batch that passed its checks and that no workflow commits."""
    batch = await staged(context, body, mapping)
    async with runtime(WORKER) as (work, storage):
        batch = await validate_batch(work, storage, context, batch.id, actor=ACTOR)
    assert batch.status is ingestion.BatchStatus.VALIDATED
    return batch


async def commit(context: TenantContext, batch_id: uuid.UUID) -> ingestion.Batch:
    async with runtime(WORKER) as (work, storage):
        return await commit_batch(work, storage, context, batch_id, actor=ACTOR)


async def committed(context: TenantContext, body: bytes, mapping: ingestion.ColumnMapping = ITEMS) -> ingestion.Batch:
    batch = await commit(context, (await validated(context, body, mapping)).id)
    assert batch.status is ingestion.BatchStatus.COMMITTED
    return batch


async def query(context: TenantContext, statement: str) -> list[dict[str, Any]]:
    async with runtime(API) as (work, _), work.transaction(context) as connection:
        return [dict(row) for row in (await connection.execute(text(statement))).mappings()]


async def current(context: TenantContext) -> dict[str, tuple[str, bool]]:
    rows = await query(context, "SELECT item_code, description, active FROM catalog.items")
    return {row["item_code"]: (row["description"], row["active"]) for row in rows}


async def history(context: TenantContext) -> list[tuple[str, str, bool, uuid.UUID | None]]:
    """Every version of every item, by code and then by the time it became valid."""
    rows = await query(
        context,
        "SELECT item_code, description, active, batch_id FROM catalog.items_history ORDER BY item_code, valid_from",
    )
    return [(row["item_code"], row["description"], row["active"], row["batch_id"]) for row in rows]


async def events(context: TenantContext, action: str = "master_data.loaded") -> list[audit.Event]:
    async with runtime(API) as (work, _):
        found, _cursor = await audit.list_events(work, context, audit.EventFilter(action=action), PageParams(50, None))
    return found


def test_an_accepted_items_upload_updates_master_data_and_keeps_its_history(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, items(("A", "Anvil"), ("B", "Bolt")))
        first = await ingested(api, acme, upload["id"], ITEMS)
        upload = await uploaded(api, acme, items(("A", "Anvil XL"), ("B", "Bolt")))
        second = await ingested(api, acme, upload["id"], ITEMS)

        assert (first["status"], first["snapshot_id"]) == ("committed", None)
        assert second["status"] == "committed"
        assert await current(acme) == {"A": ("Anvil XL", True), "B": ("Bolt", True)}
        assert await history(acme) == [
            ("A", "Anvil", True, uuid.UUID(first["id"])),
            ("A", "Anvil XL", True, uuid.UUID(second["id"])),
            ("B", "Bolt", True, uuid.UUID(first["id"])),
        ]
        assert {event.target_id for event in await events(acme)} == {first["id"], second["id"]}

    with_api(scenario)


def test_an_unchanged_row_adds_no_history(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, items(("A", "Anvil")))
        await committed(acme, items(("A", "Anvil")))
        assert await history(acme) == [("A", "Anvil", True, first.id)]

    asyncio.run(scenario())


def test_a_code_missing_from_a_full_load_is_inactive_not_deleted(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, items(("A", "Anvil"), ("B", "Bolt")))
        second = await committed(acme, items(("A", "Anvil")))

        assert await current(acme) == {"A": ("Anvil", True), "B": ("Bolt", False)}
        assert await history(acme) == [
            ("A", "Anvil", True, first.id),
            ("B", "Bolt", True, first.id),
            ("B", "Bolt", False, second.id),
        ]
        async with runtime(API) as (work, _):
            read = await catalog.read_master_data(work, acme)
        assert read["items"].column("item_code").to_pylist() == ["A"]

    asyncio.run(scenario())


def test_many_missing_codes_are_deactivated_a_bounded_statement_at_a_time(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short file for a large catalog: one statement over every missing code would pass the statement timeout."""
    sizes: list[int] = []
    execute = AsyncConnection.execute

    async def watched(self: AsyncConnection, statement: Any, parameters: Any = None, **kwargs: Any) -> Any:  # noqa: ANN401
        if isinstance(parameters, dict) and "ids" in parameters:
            sizes.append(len(parameters["ids"]))
        return await execute(self, statement, parameters, **kwargs)

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await committed(acme, items(*((f"C{n}", "Item") for n in range(6))))
        with monkeypatch.context() as patch:  # not undo(): the database's name is patched by the fixture
            patch.setattr(master_tables, "BATCH_ROWS", 2)
            patch.setattr(AsyncConnection, "execute", watched)
            last = await committed(acme, items(("C0", "Item")))

        assert sizes == [2, 2, 1]
        assert {code for code, (_, active) in (await current(acme)).items() if active} == {"C0"}
        assert [row[3] for row in await history(acme) if not row[2]] == [last.id] * 5

    asyncio.run(scenario())


def test_a_committed_load_is_finished_after_the_versions_it_made(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await committed(acme, items(("A", "Anvil"), ("B", "Bolt")))
        batch = await committed(acme, items(("A", "Anvil XL")))  # one row written, one deactivated
        made = await query(acme, f"SELECT valid_from FROM catalog.items_history WHERE batch_id = '{batch.id}'")  # noqa: S608
        assert len(made) == 2 and batch.finished_at is not None
        assert batch.finished_at >= max(row["valid_from"] for row in made)

    asyncio.run(scenario())


def test_a_code_sent_again_is_active_again(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await committed(acme, items(("A", "Anvil"), ("B", "Bolt")))
        await committed(acme, items(("A", "Anvil")))
        third = await committed(acme, items(("A", "Anvil"), ("B", "Bolt")))

        assert (await current(acme))["B"] == ("Bolt", True)
        assert (await history(acme))[-1] == ("B", "Bolt", True, third.id)

    asyncio.run(scenario())


def test_master_batches_that_commit_at_once_apply_in_one_order(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        batches = [await validated(acme, items(("A", f"v{n}"), (f"N{n}", "new"))) for n in range(4)]
        async with runtime(WORKER) as (work, storage):
            # Each twice: a slow attempt and the retry that Temporal starts after it.
            done = await asyncio.gather(
                *(commit_batch(work, storage, acme, batch.id, actor=ACTOR) for batch in batches * 2)
            )
        assert {batch.status for batch in done} == {ingestion.BatchStatus.COMMITTED}

        versions = [row for row in await history(acme) if row[0] == "A"]
        assert sorted(description for _, description, _, _ in versions) == ["v0", "v1", "v2", "v3"]
        last = int(versions[-1][1][1:])  # the load that committed last: the current rows are exactly its file
        state = await current(acme)
        assert set(state) == {"A", "N0", "N1", "N2", "N3"}
        assert {code for code, (_, active) in state.items() if active} == {"A", f"N{last}"}
        assert state["A"] == (f"v{last}", True)

    asyncio.run(scenario())


def test_a_retried_master_commit_applies_once(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise ConnectionError

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        batch = await validated(acme, items(("A", "Anvil")))
        with monkeypatch.context() as patch:
            patch.setattr(master_data, "record", broken)  # the last write of the transaction
            with pytest.raises(ConnectionError):
                await commit(acme, batch.id)
        assert await current(acme) == {} and await history(acme) == []

        first = await commit(acme, batch.id)
        assert await commit(acme, batch.id) == first
        assert first.status is ingestion.BatchStatus.COMMITTED
        assert await history(acme) == [("A", "Anvil", True, batch.id)]
        assert len(await events(acme)) == 1

    asyncio.run(scenario())


def test_master_data_the_catalog_refuses_fails_with_why_and_changes_nothing(
    migrated: str, tenants: list[TenantContext]
) -> None:
    mapping = ingestion.ColumnMapping(dataset="items", columns={**ITEMS.columns, "attributes": "extra"})
    body = b'sku,name,unit,status,extra\nB,Bolt,UN,active,[7]\nA,Anvil,UN,active,{}\nC,Cog,UN,active,"[""leak""]"\n'

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        batch = await validated(acme, body, mapping)
        failed = await commit(acme, batch.id)
        assert failed.status is ingestion.BatchStatus.FAILED
        # Rows count data rows from 0 in the file's order, not the catalog's; the values stay out of the batch.
        assert failed.problems == ({"rule": "attributes", "column": "attributes", "rows": 2, "first_rows": [0, 2]},)
        assert "leak" not in repr(failed.problems)
        assert await commit(acme, batch.id) == failed  # a retry finds it final and changes nothing
        assert await current(acme) == {}
        assert await history(acme) == []
        assert await events(acme) == []
        assert len(await events(acme, "batch.failed")) == 1  # once, though committed twice

    asyncio.run(scenario())


def test_master_data_history_is_tenant_isolated(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await committed(acme, items(("A", "Anvil")))
        await committed(globex, items(("Z", "Zinc")))  # a full load of one tenant leaves the other alone

        assert await current(acme) == {"A": ("Anvil", True)}
        assert [row[0] for row in await history(acme)] == ["A"]
        assert [row[0] for row in await history(globex)] == ["Z"]
        for role in (API, WORKER):
            connection = await connect(role, migrated)
            try:
                assert await connection.fetchval("SELECT count(*) FROM catalog.items_history") == 0  # no tenant set
                await connection.execute("SELECT set_config('app.tenant_id', $1, false)", str(acme.tenant_id))
                for statement in (
                    "UPDATE catalog.items_history SET active = false",
                    "DELETE FROM catalog.items_history",
                    "DELETE FROM catalog.items",
                    "TRUNCATE catalog.items_history",
                ):
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await connection.execute(statement)
            finally:
                await connection.close()

    asyncio.run(scenario())


SOLD_UNTIL = ingestion.ColumnMapping(dataset="items", columns={**ITEMS.columns, "end_date": "last"})


def test_the_items_that_are_no_longer_sold(migrated: str, tenants: list[TenantContext]) -> None:
    rows = [
        "GONE,active,2026-01-01",
        "LEFT,active,",
        "NOW,active,",
        "PAST,active,2026-03-10",
        "STOPPED,discontinued,",
        "STOPPED ON,discontinued,2026-02-01",
        "STOPS LATER,discontinued,2026-12-31",
        "TODAY,active,2026-06-01",
    ]

    def body(lines: list[str]) -> bytes:
        parts = [line.split(",") for line in lines]
        text_rows = [f"{code},{code},UN,{status},{last}" for code, status, last in parts]
        return ("\n".join(["sku,name,unit,status,last", *text_rows]) + "\n").encode()

    async def load(context: TenantContext, lines: list[str]) -> None:
        await commit(context, (await validated(context, body(lines), SOLD_UNTIL)).id)

    async def sold_until(context: TenantContext) -> dict[str, date | None]:
        async with runtime(WORKER) as (work, _):
            table = await catalog.read_items_no_longer_sold(work, context, date(2026, 6, 1))
        return dict(zip(table["item_code"].to_pylist(), table["last_day_sold"].to_pylist(), strict=True))

    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await load(acme, rows)
        await load(acme, rows[2:])  # GONE and LEFT are missing from the last full load
        assert await sold_until(acme) == {
            "GONE": date(2026, 1, 1),
            "LEFT": None,
            "PAST": date(2026, 3, 10),
            "STOPPED": None,
            "STOPPED ON": date(2026, 2, 1),
        }
        assert await sold_until(globex) == {}

    asyncio.run(scenario())


LAUNCHED = ingestion.ColumnMapping(dataset="items", columns={**ITEMS.columns, "launch_date": "launch"})


def test_the_items_launched_after_a_day(migrated: str, tenants: list[TenantContext]) -> None:
    rows = [
        "GONE,2026-03-01",
        "LATER,2027-01-01",
        "NEXT,2026-01-06",
        "OLD,2020-01-01",
        "THAT DAY,2026-01-05",
        "UNKNOWN,",
    ]

    def body(lines: list[str]) -> bytes:
        parts = [line.split(",") for line in lines]
        text_rows = [f"{code},{code},UN,active,{launch}" for code, launch in parts]
        return ("\n".join(["sku,name,unit,status,launch", *text_rows]) + "\n").encode()

    async def launched(context: TenantContext) -> list[tuple[str, date]]:
        async with runtime(WORKER) as (work, _):
            table = await catalog.read_items_launched_after(work, context, date(2026, 1, 5))
        return list(zip(table["item_code"].to_pylist(), table["launch_date"].to_pylist(), strict=True))

    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await committed(acme, body(rows), LAUNCHED)
        await committed(acme, body(rows[1:]), LAUNCHED)  # GONE is missing from the last full load
        assert await launched(acme) == [
            ("GONE", date(2026, 3, 1)),
            ("LATER", date(2027, 1, 1)),
            ("NEXT", date(2026, 1, 6)),
        ]
        assert await launched(globex) == []

    asyncio.run(scenario())
