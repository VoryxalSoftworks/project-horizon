"""Hierarchy batches committed into the catalog (issue #242), on a migrated throwaway database and the local stack:
levels, nodes and leaves load together as one version, an incomplete set waits and says what it lacks, and
commits that happen at once or again apply once.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from test_ingestion import ACTOR, new_tenant, runtime
from test_master_data_commit import commit, committed, items, query, validated
from test_upload_routes import Api, ingested, until, uploaded, with_api

from horizon.core.db_roles import API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.catalog import api as catalog
from horizon.modules.catalog.application import master_data
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.snapshots import commit_batch

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


def _mapping(dataset: str, *columns: str) -> ingestion.ColumnMapping:
    return ingestion.ColumnMapping(dataset=dataset, columns={name: name for name in columns})


LEVELS = _mapping("hierarchy_levels", "hierarchy", "level", "level_name")
NODES = _mapping("hierarchy_nodes", "hierarchy", "level", "node_code", "node_name", "parent_code")
LEAVES = _mapping("hierarchy_leaves", "hierarchy", "member_code", "node_code")
LEVELS_FILE = b"hierarchy,level,level_name\nproduct,1,item\nproduct,2,brand\nproduct,3,category\n"
NODES_FILE = b"hierarchy,level,node_code,node_name,parent_code\nproduct,3,CAT,Tools,\nproduct,2,BR,Acme,CAT\n"
LEAVES_FILE = b"hierarchy,member_code,node_code\nproduct,A,BR\nproduct,B,BR\n"
SET = ((LEVELS_FILE, LEVELS), (NODES_FILE, NODES), (LEAVES_FILE, LEAVES))


async def validated_set(context: TenantContext, *files: tuple[bytes, ingestion.ColumnMapping]) -> list[uuid.UUID]:
    """Items A and B in the catalog, then a validated batch of each file that no workflow commits."""
    await committed(context, items(("A", "Anvil"), ("B", "Bolt")))
    return [(await validated(context, body, mapping)).id for body, mapping in files]


async def statuses(context: TenantContext, batch_ids: list[uuid.UUID]) -> list[ingestion.BatchStatus]:
    async with runtime(WORKER) as (work, _):
        return [(await ingestion.get_batch(work, context, batch_id)).status for batch_id in batch_ids]


async def versions(context: TenantContext) -> dict[str, list[tuple[int, int]]]:
    """Each hierarchy's versions as (version, leaves)."""
    rows = await query(
        context,
        """
        SELECT h.dimension, v.version, (SELECT count(*) FROM catalog.hierarchy_leaves l WHERE l.version_id = v.id) n
        FROM catalog.hierarchy_versions v JOIN catalog.hierarchies h ON h.id = v.hierarchy_id
        ORDER BY h.dimension, v.version
        """,
    )
    found: dict[str, list[tuple[int, int]]] = {}
    for row in rows:
        found.setdefault(row["dimension"], []).append((row["version"], row["n"]))
    return found


async def hierarchy_events(context: TenantContext) -> list[audit.Event]:
    async with runtime(API) as (work, _):
        found, _cursor = await audit.list_events(
            work, context, audit.EventFilter(action="master_data.loaded"), PageParams(50, None)
        )
    return [event for event in found if event.target_type == "batch" and "product_hierarchy_version" in event.details]


def test_three_validated_batches_make_one_version(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        ids = await validated_set(acme, *SET)

        done = await commit(acme, ids[2])
        assert done.status is ingestion.BatchStatus.COMMITTED and done.waiting_for == ()
        assert await statuses(acme, ids) == [ingestion.BatchStatus.COMMITTED] * 3
        assert await versions(acme) == {"product": [(1, 2)]}
        async with runtime(WORKER) as (work, _):
            read = await catalog.read_master_data(work, acme)
        assert sorted(read["hierarchy_nodes"].column("node_code").to_pylist()) == ["BR", "CAT"]
        [event] = await hierarchy_events(acme)
        assert event.details == {
            "hierarchy_levels": str(ids[0]),
            "hierarchy_nodes": str(ids[1]),
            "hierarchy_leaves": str(ids[2]),
            "product_hierarchy_version": 1,
        }

    asyncio.run(scenario())


def test_an_invalid_tree_changes_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    orphan = b"hierarchy,level,node_code,node_name,parent_code\nproduct,3,CAT,Tools,\nproduct,2,BR,Acme,NONE\n"

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        ids = await validated_set(acme, (LEVELS_FILE, LEVELS), (orphan, NODES), (LEAVES_FILE, LEAVES))
        with pytest.raises(catalog.InvalidHierarchy):
            await commit(acme, ids[0])
        assert await statuses(acme, ids) == [ingestion.BatchStatus.VALIDATED] * 3
        assert await versions(acme) == {}

    asyncio.run(scenario())


def test_an_incomplete_set_changes_nothing_and_names_what_is_missing(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def batch(api: Api, context: TenantContext, batch_id: str) -> dict[str, Any]:
        return (await api.http.get(f"/v1/batches/{batch_id}", headers=api.caller(context))).json()  # type: ignore[no-any-return]

    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        for tenant in (acme, globex):
            await committed(tenant, items(("A", "Anvil"), ("B", "Bolt")))
        await validated(globex, LEAVES_FILE, LEAVES)  # another tenant's leaves never complete acme's set

        levels = await ingested(api, acme, (await uploaded(api, acme, LEVELS_FILE))["id"], LEVELS)
        assert (levels["status"], levels["waiting_for"]) == ("validated", ["hierarchy_nodes", "hierarchy_leaves"])
        nodes = await ingested(api, acme, (await uploaded(api, acme, NODES_FILE))["id"], NODES)
        assert (nodes["status"], nodes["waiting_for"]) == ("validated", ["hierarchy_leaves"])
        assert (await batch(api, acme, levels["id"]))["waiting_for"] == ["hierarchy_leaves"]
        assert await versions(acme) == {}

        leaves = await ingested(api, acme, (await uploaded(api, acme, LEAVES_FILE))["id"], LEAVES)
        if leaves["status"] == "validated":  # the commit runs after validation, in the same workflow
            leaves = await until(lambda: batch(api, acme, leaves["id"]), lambda found: found["status"] != "validated")
        assert (leaves["status"], leaves["waiting_for"]) == ("committed", [])
        assert (await batch(api, acme, levels["id"]))["status"] == "committed"
        assert await versions(acme) == {"product": [(1, 2)]}
        assert await versions(globex) == {}

    with_api(scenario)


def test_concurrent_commits_make_one_version(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        ids = await validated_set(acme, *SET)
        async with runtime(WORKER) as (work, storage):
            # Each batch's commit twice: a slow attempt and the retry that Temporal starts after it.
            done = await asyncio.gather(
                *(commit_batch(work, storage, acme, batch_id, actor=ACTOR) for batch_id in ids * 2)
            )
        assert {batch.status for batch in done} == {ingestion.BatchStatus.COMMITTED}
        assert await versions(acme) == {"product": [(1, 2)]}
        assert len(await hierarchy_events(acme)) == 1

    asyncio.run(scenario())


def test_a_newer_set_replaces_the_tree_and_keeps_every_leaf(migrated: str, tenants: list[TenantContext]) -> None:
    more = b"hierarchy,member_code,node_code\nproduct,A,BR\nproduct,B,BR\nproduct,C,BR\n"

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await validated_set(acme, *SET)
        await commit(acme, first[0])
        await committed(acme, items(("A", "Anvil"), ("B", "Bolt"), ("C", "Clamp")))
        second = [(await validated(acme, body, mapping)).id for body, mapping in SET[:2]]
        second.append((await validated(acme, more, LEAVES)).id)
        assert (await commit(acme, second[1])).status is ingestion.BatchStatus.COMMITTED
        assert await versions(acme) == {"product": [(1, 2), (2, 3)]}

    asyncio.run(scenario())


def test_a_retried_hierarchy_commit_applies_once(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise ConnectionError

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        ids = await validated_set(acme, *SET)
        with monkeypatch.context() as patch:
            patch.setattr(master_data, "record", broken)  # the last write of the transaction
            with pytest.raises(ConnectionError):
                await commit(acme, ids[0])
        assert await statuses(acme, ids) == [ingestion.BatchStatus.VALIDATED] * 3
        assert await versions(acme) == {}

        first = await commit(acme, ids[0])
        assert await commit(acme, ids[0]) == first
        assert first.status is ingestion.BatchStatus.COMMITTED
        assert await versions(acme) == {"product": [(1, 2)]}
        assert len(await hierarchy_events(acme)) == 1

    asyncio.run(scenario())
