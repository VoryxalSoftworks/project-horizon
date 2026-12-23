"""The canonical master data in PostgreSQL (issue #13): the synthetic dataset loads without loss, hierarchy
versions are immutable, and each tenant sees only its own rows. On a migrated throwaway database of the local
stack; run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import asyncpg
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
from organizations_support import InMemoryOrganizations, no_key

from horizon.core.database import create_database_engine
from horizon.core.db_roles import API, OWNER, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.catalog import api as catalog
from horizon.modules.tenancy import api as tenancy
from horizon.synthetic import resolve, write_dataset
from horizon.synthetic.output import CANONICAL_MASTER

ACTOR = audit.Actor.operator("test")
pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory: pytest.TempPathFactory) -> dict[str, pa.Table]:
    out = tmp_path_factory.mktemp("synthetic")
    write_dataset(resolve("tiny"), out)
    return {name: pq.read_table(Path(out) / f"canonical/{name}.parquet") for name in CANONICAL_MASTER}


@asynccontextmanager
async def unit_of_work(role: str) -> AsyncIterator[UnitOfWork]:
    engine = create_database_engine(load_settings(local_database_role=role))
    try:
        yield UnitOfWork(engine)
    finally:
        await engine.dispose()


async def two_tenants() -> tuple[TenantContext, TenantContext]:
    async with unit_of_work(API) as work:
        acme = await tenancy.create_tenant(
            work, slug="acme", name="Acme", actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
        )
        globex = await tenancy.create_tenant(
            work, slug="globex", name="Globex", actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
        )
    return TenantContext(acme.id), TenantContext(globex.id)


def normalised(table: pa.Table) -> list[dict[str, object]]:
    """Rows in a stable order, with a column the source left out read as null, as the contract says."""
    rows = table.to_pylist()
    return sorted(rows, key=lambda row: tuple(str(value) for value in row.values()))


def same_rows(loaded: pa.Table, source: pa.Table) -> bool:
    absent = [name for name in loaded.column_names if name not in source.column_names]
    assert all(pc.all(pc.is_null(loaded.column(name))).as_py() for name in absent), absent
    return normalised(loaded.select(source.column_names)) == normalised(source)


def test_the_synthetic_master_data_loads_without_loss(migrated: str, synthetic: dict[str, pa.Table]) -> None:
    async def scenario() -> tuple[catalog.MasterDataLoad, dict[str, pa.Table]]:
        acme, _ = await two_tenants()
        async with unit_of_work(WORKER) as work:
            loaded = await catalog.load_master_data(work, acme, synthetic, actor=ACTOR)
        async with unit_of_work(API) as work:
            return loaded, await catalog.read_master_data(work, acme)

    loaded, read = asyncio.run(scenario())
    assert loaded.hierarchy_versions == {"product": 1, "location": 1, "customer": 1, "channel": 1}
    for name, source in synthetic.items():
        assert read[name].num_rows == source.num_rows, name
        assert same_rows(read[name], source), name


def test_a_reload_rewrites_only_what_changed(migrated: str, synthetic: dict[str, pa.Table]) -> None:
    items = synthetic["items"]
    renamed = items.set_column(1, "description", pa.array(["Renamed"] * items.num_rows))
    nodes = synthetic["hierarchy_nodes"]
    names = pc.if_else(
        pc.equal(nodes.column("level"), pa.scalar(2, pa.int64())), pa.scalar("New name"), nodes.column("node_name")
    )
    retitled = nodes.set_column(nodes.column_names.index("node_name"), "node_name", names)

    async def scenario() -> tuple[list[catalog.MasterDataLoad], dict[str, pa.Table]]:
        acme, _ = await two_tenants()
        async with unit_of_work(WORKER) as work:
            loads = [
                await catalog.load_master_data(work, acme, synthetic, actor=ACTOR),
                await catalog.load_master_data(work, acme, synthetic, actor=ACTOR),  # identical: nothing to write
                await catalog.load_master_data(work, acme, {**synthetic, "items": renamed}, actor=ACTOR),
                await catalog.load_master_data(
                    work,
                    acme,
                    {**synthetic, "items": renamed, "hierarchy_nodes": retitled},
                    actor=ACTOR,
                ),
            ]
        async with unit_of_work(API) as work:
            return loads, await catalog.read_master_data(work, acme)

    (first, same, renaming, retitling), read = asyncio.run(scenario())
    assert first.rows["items"] == items.num_rows and same.rows == dict.fromkeys(first.rows, 0)
    assert same.hierarchy_versions == first.hierarchy_versions == dict.fromkeys(first.hierarchy_versions, 1)
    assert renaming.rows["items"] == items.num_rows and renaming.hierarchy_versions["product"] == 1
    assert retitling.hierarchy_versions == {"product": 2, "location": 2, "customer": 2, "channel": 2}
    assert read["items"].num_rows == items.num_rows  # updated in place, not duplicated
    assert set(read["items"].column("description").to_pylist()) == {"Renamed"}
    level_two = pc.equal(read["hierarchy_nodes"].column("level"), pa.scalar(2, pa.int64()))
    assert set(read["hierarchy_nodes"].filter(level_two).column("node_name").to_pylist()) == {"New name"}


def test_a_load_is_recorded_only_when_it_changes_something(migrated: str, synthetic: dict[str, pa.Table]) -> None:
    async def scenario() -> list[audit.Event]:
        acme, _ = await two_tenants()
        async with unit_of_work(WORKER) as work:
            for _ in range(2):  # the second changes nothing
                await catalog.load_master_data(work, acme, synthetic, actor=ACTOR)
        async with unit_of_work(API) as work:
            wanted = audit.EventFilter(action="master_data.loaded")
            events, _ = await audit.list_events(work, acme, wanted, PageParams(10, None))
        return events

    (event,) = asyncio.run(scenario())
    assert event.details["items"] == synthetic["items"].num_rows
    assert event.details["product_hierarchy_version"] == 1


def test_another_tenant_sees_no_master_data(migrated: str, synthetic: dict[str, pa.Table]) -> None:
    async def scenario() -> dict[str, pa.Table]:
        acme, globex = await two_tenants()
        async with unit_of_work(WORKER) as work:
            await catalog.load_master_data(work, acme, synthetic, actor=ACTOR)
        async with unit_of_work(API) as work:
            return await catalog.read_master_data(work, globex)

    assert all(table.num_rows == 0 for table in asyncio.run(scenario()).values())


def test_a_write_the_database_refuses_names_no_value(
    migrated: str, connect: Connect, synthetic: dict[str, pa.Table]
) -> None:
    async def scenario() -> None:
        acme, _ = await two_tenants()
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute(f'REVOKE INSERT ON catalog.channels FROM "{WORKER}"')
        finally:
            await owner.close()
        async with unit_of_work(WORKER) as work:
            await catalog.load_master_data(work, acme, {"channels": synthetic["channels"]}, actor=ACTOR)

    with pytest.raises(catalog.MasterDataRejected) as error:
        asyncio.run(scenario())
    assert error.value.sqlstate == "42501"  # insufficient_privilege
    assert "VAREJO" not in str(error.value) and error.value.__suppress_context__  # no row values travel along


def test_a_dataset_that_breaks_its_contract_is_refused_before_writing(
    migrated: str, synthetic: dict[str, pa.Table]
) -> None:
    async def scenario() -> dict[str, pa.Table]:
        acme, _ = await two_tenants()
        doubled = pa.concat_tables([synthetic["channels"], synthetic["channels"]])
        async with unit_of_work(WORKER) as work:
            with pytest.raises(catalog.InvalidDataset) as error:
                await catalog.load_master_data(
                    work, acme, {"items": synthetic["items"], "channels": doubled}, actor=ACTOR
                )
            assert error.value.report.counts() == {("duplicate_key", None): synthetic["channels"].num_rows}
        async with unit_of_work(API) as work:
            return await catalog.read_master_data(work, acme)

    assert asyncio.run(scenario())["items"].num_rows == 0  # nothing of the load was written


def test_hierarchy_versions_cannot_be_changed(migrated: str, connect: Connect, synthetic: dict[str, pa.Table]) -> None:
    async def scenario() -> None:
        acme, _ = await two_tenants()
        async with unit_of_work(WORKER) as work:
            await catalog.load_master_data(work, acme, synthetic, actor=ACTOR)
        connection = await connect(WORKER, migrated)
        try:
            async with connection.transaction():
                await connection.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
                await connection.execute("UPDATE catalog.hierarchy_nodes SET name = 'x'")
        finally:
            await connection.close()

    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        asyncio.run(scenario())


def test_attributes_round_trip_as_json(migrated: str, synthetic: dict[str, pa.Table]) -> None:
    channels = synthetic["channels"]
    values = ['{"b": [1, 2.5], "a": "x"}', None, "{}"][: channels.num_rows]
    with_attributes = channels.append_column("attributes", pa.array(values, pa.string()))

    async def scenario() -> pa.Table:
        acme, _ = await two_tenants()
        async with unit_of_work(WORKER) as work:
            await catalog.load_master_data(work, acme, {"channels": with_attributes}, actor=ACTOR)
        async with unit_of_work(API) as work:
            return (await catalog.read_master_data(work, acme))["channels"]

    read = {row["channel_code"]: row["attributes"] for row in asyncio.run(scenario()).to_pylist()}
    expected = {
        code: (json.dumps(json.loads(v), sort_keys=True) if v and v != "{}" else None)
        for code, v in zip(channels.column("channel_code").to_pylist(), values, strict=True)
    }
    assert read == expected


@pytest.mark.parametrize("value", ['{"a": NaN}', '{"a": "\\u0000"}', "[1]"])
def test_attributes_the_database_cannot_hold_are_refused_first(
    migrated: str, synthetic: dict[str, pa.Table], value: str
) -> None:
    channels = synthetic["channels"].slice(0, 1)
    bad = channels.append_column("attributes", pa.array([value], pa.string()))

    async def scenario() -> None:
        acme, _ = await two_tenants()
        async with unit_of_work(WORKER) as work:
            await catalog.load_master_data(work, acme, {"channels": bad}, actor=ACTOR)

    with pytest.raises(catalog.InvalidAttributes):
        asyncio.run(scenario())


def test_a_leaf_must_name_a_known_entity(migrated: str, synthetic: dict[str, pa.Table]) -> None:
    leaves = synthetic["hierarchy_leaves"].to_pylist()
    first = next(i for i, leaf in enumerate(leaves) if leaf["hierarchy"] == "product")
    leaves[first] = {**leaves[first], "member_code": "GHOST"}
    schema = synthetic["hierarchy_leaves"].schema
    datasets = {**synthetic, "hierarchy_leaves": pa.Table.from_pylist(leaves, schema=schema)}

    async def scenario() -> None:
        acme, _ = await two_tenants()
        async with unit_of_work(WORKER) as work:
            await catalog.load_master_data(work, acme, datasets, actor=ACTOR)

    with pytest.raises(catalog.InvalidHierarchy, match="1 leaves name no known items code"):
        asyncio.run(scenario())


def test_nodes_and_leaves_without_levels_are_refused_not_dropped(synthetic: dict[str, pa.Table]) -> None:
    levels = synthetic["hierarchy_levels"]
    without_customer = levels.filter(pc.not_equal(levels.column("hierarchy"), pa.scalar("customer")))

    async def scenario() -> None:
        work = UnitOfWork(None)  # type: ignore[arg-type]  # refused before any database access
        await catalog.load_master_data(
            work,
            TenantContext(uuid4()),
            {**synthetic, "hierarchy_levels": without_customer},
            actor=ACTOR,
        )

    with pytest.raises(catalog.InvalidHierarchy, match="customer: levels"):
        asyncio.run(scenario())


def test_a_hierarchy_without_leaves_loads(migrated: str, synthetic: dict[str, pa.Table]) -> None:
    leaves = synthetic["hierarchy_leaves"]
    datasets = {
        **synthetic,
        "hierarchy_leaves": leaves.filter(pc.not_equal(leaves.column("hierarchy"), pa.scalar("channel"))),
    }

    async def scenario() -> catalog.MasterDataLoad:
        acme, _ = await two_tenants()
        async with unit_of_work(WORKER) as work:
            return await catalog.load_master_data(work, acme, datasets, actor=ACTOR)

    assert asyncio.run(scenario()).hierarchy_versions["channel"] == 1


def test_known_codes_are_every_code_of_the_tenant_only(migrated: str, synthetic: dict[str, pa.Table]) -> None:
    """Referential integrity asks what master data has (02-data-platform §2.2), inactive entities included."""

    async def scenario() -> tuple[dict[str, pa.Array], dict[str, pa.Array], dict[str, pa.Array]]:
        acme, globex = await two_tenants()
        async with unit_of_work(WORKER) as work:
            await catalog.load_master_data(work, acme, synthetic, actor=ACTOR)
            async with work.transaction(acme) as connection:
                await connection.exec_driver_sql(
                    "UPDATE catalog.items SET active = false "
                    "WHERE item_code = (SELECT min(item_code) FROM catalog.items)"
                )
            return (
                await catalog.read_known_codes(work, acme),
                await catalog.read_known_codes(work, acme, active_only=True),
                await catalog.read_known_codes(work, globex),
            )

    every, active, theirs = asyncio.run(scenario())

    assert set(every) == {"item_code", "location_code", "customer_code", "channel_code"}
    assert sorted(every["item_code"].to_pylist()) == sorted(synthetic["items"].column("item_code").to_pylist())
    assert len(active["item_code"]) == len(every["item_code"]) - 1
    assert all(len(codes) == 0 for codes in theirs.values())
