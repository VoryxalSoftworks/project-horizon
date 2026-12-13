"""Placeholders for the codes a committed fact batch names and master data lacks (issue #246), on a migrated
throwaway database and the local stack.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from typing import Any

import pyarrow as pa
import pytest
from test_dq_history import THIS_WEEK, weekly
from test_ingestion import ACTOR, new_tenant, runtime
from test_inventory_snapshots import SMALL as STOCK
from test_inventory_snapshots import body as balances
from test_master_data_commit import commit, committed, events, items, query, validated

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.core.db_roles import API, WORKER
from horizon.core.tenancy import TenantContext
from horizon.modules.catalog import api as catalog
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.snapshots import commit_batch

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

WEEKLY = ingestion.ColumnMapping(
    dataset="demand_history",
    columns={"item_code": "sku", "period_start": "week", "quantity": "qty"},
    constants={"observation_state": "observed"},
    grain=Grain(frozenset({"item_code"}), "week"),
)
BY_LOCATION = ingestion.ColumnMapping(
    dataset="demand_history",
    columns={"item_code": "sku", "location_code": "branch", "period_start": "week", "quantity": "qty"},
    constants={"observation_state": "observed"},
    grain=Grain(frozenset({"item_code", "location_code"}), "week"),
)


async def demand(context: TenantContext, *codes: str, mapping: ingestion.ColumnMapping = WEEKLY) -> ingestion.Batch:
    """A committed demand batch naming the item codes, at location 01 when the mapping has locations."""
    if mapping is WEEKLY:
        body = weekly(codes, range(-2, 0))
    else:
        body = ("sku,branch,week,qty\n" + "".join(f"{code},01,{THIS_WEEK},5\n" for code in codes)).encode()
    batch = await commit(context, (await validated(context, body, mapping)).id)
    assert batch.status is ingestion.BatchStatus.COMMITTED
    return batch


async def entities(context: TenantContext, table: str = "items", code: str = "item_code") -> dict[str, Any]:
    """Each code of the table with (placeholder, active)."""
    rows = await query(context, f"SELECT {code} AS code, placeholder, active FROM catalog.{table}")  # noqa: S608
    return {row["code"]: (row["placeholder"], row["active"]) for row in rows}


async def item_history(context: TenantContext) -> list[tuple[str, str, bool]]:
    rows = await query(
        context, "SELECT item_code, description, placeholder FROM catalog.items_history ORDER BY item_code, valid_from"
    )
    return [(row["item_code"], row["description"], row["placeholder"]) for row in rows]


async def load(context: TenantContext, dataset: str, *rows: dict[str, str]) -> None:
    table = pa.Table.from_pylist(list(rows), schema=arrow_schema(CONTRACTS[dataset]))
    async with runtime(WORKER) as (work, _):
        await catalog.load_master_data(work, context, {dataset: table}, actor=ACTOR)


def item(code: str, description: str | None = None, uom: str = "UN") -> dict[str, str]:
    return {"item_code": code, "description": description or code, "uom": uom, "lifecycle_status": "active"}


async def set_severity(context: TenantContext, severity: ingestion.Severity) -> None:
    async with runtime(API) as (work, _):
        await ingestion.set_severity(work, context, severity, actor=ACTOR)


def test_an_unknown_code_gets_one_placeholder_when_integrity_is_a_warning(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> tuple[dict[str, Any], list[tuple[str, str, bool]], list[object]]:
        acme = await new_tenant(tenants, "acme")
        await committed(acme, items(("A", "Anvil"), ("C", "Cog")))
        await committed(acme, items(("A", "Anvil")))  # C is inactive, and still a known code
        await demand(acme, "A", "B", "C")
        await demand(acme, "B", "D")
        found = await events(acme, "snapshot.created")
        return (
            await entities(acme),
            await item_history(acme),
            [event.details.get("placeholders_items") for event in found],
        )

    current, history, details = asyncio.run(scenario())

    assert current == {"A": (False, True), "B": (True, True), "C": (False, False), "D": (True, True)}
    assert [row for row in history if row[0] in {"B", "D"}] == [("B", "B", True), ("D", "D", True)]
    assert details == [1, 1]  # B, then D


def test_a_dimension_without_master_data_gets_no_placeholders(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        await demand(acme, "A", "B", mapping=BY_LOCATION)  # no location is known: 01 is not reported either
        return await entities(acme), await entities(acme, "locations", "location_code")

    current, locations = asyncio.run(scenario())

    assert current == {"A": (False, True), "B": (True, True)}
    assert locations == {}


def test_inventory_batches_add_placeholders_too(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        await load(acme, "locations", {"location_code": "02", "name": "Two", "location_type": "store"})
        batch = await validated(acme, balances(("B", str(THIS_WEEK), 4)), STOCK)
        assert (await commit(acme, batch.id)).status is ingestion.BatchStatus.COMMITTED
        return await entities(acme), await entities(acme, "locations", "location_code")

    current, locations = asyncio.run(scenario())

    assert current == {"A": (False, True), "B": (True, True)}
    assert locations == {"01": (True, True), "02": (False, True)}


def test_a_master_data_load_replaces_a_placeholder(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> tuple[dict[str, Any], list[tuple[str, str, bool]]]:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        await demand(acme, "B", "D")
        await committed(acme, items(("A", "Anvil"), ("B", "Bolt"), ("D", "D")))
        return await entities(acme), await item_history(acme)

    current, history = asyncio.run(scenario())

    assert current == {"A": (False, True), "B": (False, True), "D": (False, True)}
    assert [row for row in history if row[0] in {"B", "D"}] == [
        ("B", "B", True),
        ("B", "Bolt", False),
        ("D", "D", True),
        ("D", "D", False),
    ]


def test_a_load_with_the_placeholders_own_values_still_clears_the_mark(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> dict[str, Any]:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        await demand(acme, "B")
        [placeholder] = await query(acme, "SELECT description, uom FROM catalog.items WHERE item_code = 'B'")
        await load(acme, "items", item("B", placeholder["description"], placeholder["uom"]))
        return await entities(acme)

    assert asyncio.run(scenario())["B"] == (False, True)


def test_blocking_integrity_makes_no_placeholder(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> dict[str, Any]:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        batch = await validated(acme, weekly(("A", "B"), range(-2, 0)), WEEKLY)  # validated while it warns
        await set_severity(acme, ingestion.Severity.BLOCKING)
        assert (await commit(acme, batch.id)).status is ingestion.BatchStatus.COMMITTED
        return await entities(acme)

    assert asyncio.run(scenario()) == {"A": (False, True)}


def test_placeholders_stay_in_their_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        globex = await new_tenant(tenants, "globex")
        await load(acme, "items", item("A"))
        await load(globex, "items", item("X"))
        await demand(acme, "B")
        before = await entities(globex)
        await demand(globex, "B")
        assert before == {"X": (False, True)}
        return await entities(acme), await entities(globex)

    acme_items, globex_items = asyncio.run(scenario())

    assert acme_items == {"A": (False, True), "B": (True, True)}
    assert globex_items == {"X": (False, True), "B": (True, True)}


def test_a_demand_batch_adds_placeholders_for_every_key_of_its_grain(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        await load(acme, "locations", {"location_code": "02", "name": "Two", "location_type": "store"})
        await demand(acme, "A", "B", mapping=BY_LOCATION)  # at location 01
        return await entities(acme), await entities(acme, "locations", "location_code")

    current, locations = asyncio.run(scenario())

    assert current == {"A": (False, True), "B": (True, True)}
    assert locations == {"01": (True, True), "02": (False, True)}


def test_a_placeholder_is_still_an_unknown_code(migrated: str, tenants: list[TenantContext]) -> None:
    """For referential integrity and for readiness: nobody described it yet."""

    async def scenario() -> tuple[list[str | None], list[str | None]]:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        await demand(acme, "B")
        async with runtime(WORKER) as (work, _):
            known = await catalog.read_known_codes(work, acme)
            active = await catalog.read_known_codes(work, acme, active_only=True)
        return known["item_code"].to_pylist(), active["item_code"].to_pylist()

    assert asyncio.run(scenario()) == (["A"], ["A"])


def test_a_full_load_that_leaves_a_placeholder_out_makes_it_inactive(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> dict[str, Any]:
        acme = await new_tenant(tenants, "acme")
        await committed(acme, items(("A", "Anvil")))
        await demand(acme, "B")
        await committed(acme, items(("A", "Anvil")))
        return await entities(acme)

    assert asyncio.run(scenario()) == {"A": (False, True), "B": (True, False)}


def test_a_commit_without_unknown_codes_does_not_wait_for_a_master_data_load(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> ingestion.BatchStatus:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        batch = await validated(acme, weekly(("A",), range(-2, 0)), WEEKLY)
        async with runtime(WORKER) as (work, storage):
            async with work.transaction(acme) as connection:
                await catalog.lock_master_data_in(connection, acme, "items")  # a load of items, still running
                done = await asyncio.wait_for(commit_batch(work, storage, acme, batch.id, actor=ACTOR), 20)
        return done.status

    assert asyncio.run(scenario()) is ingestion.BatchStatus.COMMITTED


def test_batches_that_commit_at_once_make_one_placeholder_per_code(migrated: str, tenants: list[TenantContext]) -> None:
    """Two grains, so no grain lock orders them: the catalog lock does."""

    async def scenario() -> tuple[dict[str, Any], list[tuple[str, str, bool]]]:
        acme = await new_tenant(tenants, "acme")
        await load(acme, "items", item("A"))
        weekly_batch = await validated(acme, weekly(("B", "C"), range(-2, 0)), WEEKLY)
        by_location = ("sku,branch,week,qty\n" + "".join(f"{code},01,{THIS_WEEK},5\n" for code in "CD")).encode()
        located_batch = await validated(acme, by_location, BY_LOCATION)
        done = await asyncio.gather(commit(acme, weekly_batch.id), commit(acme, located_batch.id))
        assert {batch.status for batch in done} == {ingestion.BatchStatus.COMMITTED}
        return await entities(acme), await item_history(acme)

    current, history = asyncio.run(scenario())

    assert current == {"A": (False, True), "B": (True, True), "C": (True, True), "D": (True, True)}
    assert [row for row in history if row[0] != "A"] == [("B", "B", True), ("C", "C", True), ("D", "D", True)]
