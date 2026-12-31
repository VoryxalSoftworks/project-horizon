"""Unit conversions of items loaded from a file (issue #576), on a migrated throwaway database and the local stack: the
upload, the versions a load makes, the factors that limits are counted with, and tenant isolation.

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
from test_ingestion import new_tenant, runtime
from test_master_data_commit import committed, events
from test_placeholders import entities, item, load
from test_upload_routes import Api, ingested, uploaded, with_api

from horizon.core.db_roles import WORKER
from horizon.core.tenancy import TenantContext
from horizon.modules.catalog import api as catalog
from horizon.modules.ingestion import api as ingestion

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
CONVERSIONS = ingestion.ColumnMapping(
    dataset="unit_conversions",
    columns={"item_code": "sku", "from_uom": "of", "to_uom": "into", "factor": "times"},
)


def lines(*rows: str) -> bytes:
    """A whole file: item, unit, other unit, how many of the other make one."""
    return "\n".join(["sku,of,into,times", *rows, ""]).encode()


async def load_lines(context: TenantContext, *rows: str) -> ingestion.Batch:
    return await committed(context, lines(*rows), CONVERSIONS)


async def versions(context: TenantContext) -> list[dict[str, Any]]:
    statement = text("SELECT * FROM catalog.unit_conversions ORDER BY item_code, from_uom, to_uom, valid_from")
    async with runtime(WORKER) as (work, _), work.transaction(context) as connection:
        return [dict(row) for row in (await connection.execute(statement)).mappings()]


def told(rows: list[dict[str, Any]]) -> list[tuple[object, ...]]:
    names = ("item_code", "from_uom", "to_uom", "factor", "active", "batch_id")
    return [tuple(row[name] for name in names) for row in rows]


async def factors(context: TenantContext, *units: str, before: datetime | None = None) -> dict[tuple[str, str], float]:
    async with runtime(WORKER) as (work, _):
        if before is None:
            async with work.transaction(context) as connection:
                before = (await connection.execute(text("SELECT clock_timestamp()"))).scalar_one()
        found = await catalog.read_unit_factors(work, context, units, before=before)
    return {(row["item_code"], row["unit"]): row["factor"] for row in found.to_pylist()}


def test_a_file_of_conversions_is_uploaded_mapped_checked_and_committed(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        upload = await uploaded(api, acme, lines("A,UN,KG,0.5", "A,PAL,UN,480"))
        batch = await ingested(api, acme, upload["id"], CONVERSIONS)
        assert (batch["status"], batch["snapshot_id"]) == ("committed", None)
        made = uuid.UUID(batch["id"])
        assert told(await versions(acme)) == [("A", "PAL", "UN", 480, True, made), ("A", "UN", "KG", 0.5, True, made)]
        (event,) = [event for event in await events(acme) if event.target_id == batch["id"]]
        assert event.details == {"unit_conversions": 2, "deactivated": 0}

        twice = await uploaded(api, acme, lines("A,UN,KG,0.5", "A,UN,KG,0.6", "A,UN,M3,0"))
        refused = await ingested(api, acme, twice["id"], CONVERSIONS)
        assert refused["status"] in ("quarantined", "failed")
        assert len(await versions(acme)) == 2

    with_api(scenario)


def test_a_full_load_keeps_every_version(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"), item("B"))
        first = await load_lines(acme, "A,UN,KG,2", "B,UN,KG,3")
        second = await load_lines(acme, "A,UN,KG,2.5")  # A changed, and B left out
        rows = await versions(acme)
        assert told(rows) == [
            ("A", "UN", "KG", 2, True, first.id),
            ("A", "UN", "KG", 2.5, True, second.id),
            ("B", "UN", "KG", 3, True, first.id),
            ("B", "UN", "KG", 3, False, second.id),
        ]
        two = rows[1]["valid_from"]
        assert await factors(acme, "KG", before=two) == {("A", "KG"): 2, ("B", "KG"): 3}
        assert await factors(acme, "KG", before=two + timedelta(microseconds=1)) == {("A", "KG"): 2.5}

    asyncio.run(scenario())


def test_the_factor_of_an_item_in_a_unit(migrated: str, tenants: list[TenantContext]) -> None:
    """Its own unit, the row from its unit, or the inverse of the row to it; and no chain of two rows."""

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"), item("B"), item("C"))
        await load_lines(
            acme,
            *("A,UN,KG,2", "A,KG,UN,0.4"),  # both ways: the one from its unit
            *("A,PAL,UN,480", "B,UN,CX,0.1", "B,CX,KG,7"),
            "NEW,UN,KG,9",  # not in master data: a placeholder, whose unit nobody gave
        )
        assert (await entities(acme))["NEW"] == (True, True)
        assert await factors(acme, "KG", "PAL", "UN") == {
            ("A", "KG"): 2,
            ("A", "PAL"): pytest.approx(1 / 480),
            **{(code, "UN"): 1 for code in "ABC"},
        }
        assert await factors(acme) == {}

    asyncio.run(scenario())


def test_another_tenant_neither_reads_nor_writes_conversions(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        for tenant in (acme, globex):
            await load(tenant, "items", item("A"))
        await load_lines(acme, "A,UN,KG,2")
        await load_lines(globex, "A,UN,M3,4")  # a full load of one tenant leaves the other alone
        assert [(row["to_uom"], row["active"]) for row in await versions(acme)] == [("KG", True)]
        assert [(row["to_uom"], row["active"]) for row in await versions(globex)] == [("M3", True)]
        assert await factors(globex, "KG", "M3") == {("A", "M3"): 4}

        worker = await connect(WORKER, migrated)
        try:
            assert await worker.fetchval("SELECT count(*) FROM catalog.unit_conversions") == 0  # no tenant set
            await worker.execute("SELECT set_config('app.tenant_id', $1, false)", str(globex.tenant_id))
            theirs = "SELECT count(*) FROM catalog.unit_conversions WHERE tenant_id = $1"
            assert await worker.fetchval(theirs, acme.tenant_id) == 0
            insert = (
                "INSERT INTO catalog.unit_conversions "
                "(tenant_id, item_code, from_uom, to_uom, valid_from, factor, active, batch_id) "
                "VALUES ($1, 'X', 'UN', 'KG', now(), 1, true, gen_random_uuid())"
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await worker.execute(insert, acme.tenant_id)
            for statement in (
                "UPDATE catalog.unit_conversions SET active = false",
                "DELETE FROM catalog.unit_conversions",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await worker.execute(statement)
        finally:
            await worker.close()

    asyncio.run(scenario())
