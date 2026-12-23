"""Master data and hierarchies over HTTP (issue #81), on a migrated throwaway database and the local stack: create,
read, change and deactivate, the values as of a time, uploads next to edits, hierarchy versions, the audit log, the
roles and tenant isolation.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from test_ingestion import new_tenant, runtime
from test_master_data_commit import committed, events, items
from test_upload_routes import VIEWER, Api, HeaderIdentity

from horizon.core.db_roles import API, WORKER
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app
from horizon.modules.catalog import api as catalog

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

SENTINEL = "SENTINEL-MASTER-DATA-4711"
ITEM = {
    "item_code": "A",
    "description": "Anvil",
    "uom": "UN",
    "unit_cost": {"amount": "12.50"},
    "launch_date": "2026-01-01",
    "attributes": {"brand": "Acme", "sizes": [1, 2.5]},
}
ENTITIES: dict[str, tuple[str, dict[str, Any]]] = {
    "items": ("item_code", {"description": "Anvil", "uom": "UN"}),
    "locations": (
        "location_code",
        {"name": "Loja", "location_type": "store", "state": "SP", "municipality_code": "3550308"},
    ),
    "customers": ("customer_code", {"name": "Cliente", "segment": "Varejo"}),
    "channels": ("channel_code", {"name": "Loja"}),
}
TREE: dict[str, Any] = {
    "base_version": 0,
    "levels": [{"level": 1, "name": "SKU"}, {"level": 2, "name": "Brand"}, {"level": 3, "name": "Category"}],
    "nodes": [
        {"node_code": "TOOLS", "name": "Tools", "level": 3},
        {"node_code": "ACME", "name": "Acme", "level": 2, "parent_code": "TOOLS"},
        {"node_code": "GLOBEX", "name": "Globex", "level": 2, "parent_code": "TOOLS"},
    ],
    "leaves": [{"member_code": "A", "node_code": "ACME"}],
}
PRODUCT = "/v1/hierarchies/product/versions"


def with_catalog(
    tenants: list[TenantContext], scenario: Callable[[Api, TenantContext, TenantContext], Awaitable[Any]]
) -> Any:  # noqa: ANN401
    """The real app and two tenants without master data."""

    async def run() -> Any:  # noqa: ANN401
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            return await scenario(Api(http, app), acme, other)

    return asyncio.run(run())


async def created(api: Api, tenant: TenantContext, body: dict[str, Any], dataset: str = "items") -> str:
    """The path of a new entity."""
    response = await api.http.post(f"/v1/{dataset}", json=body, headers=api.caller(tenant))
    assert response.status_code == 201, response.text
    assert response.headers["location"] == f"/v1/{dataset}/{response.json()['id']}"
    return response.headers["location"]


def values(body: dict[str, Any], **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    """A creation's body as a change's: without the code."""
    return {name: value for name, value in {**body, **changes}.items() if not name.endswith("_code")}


async def change(api: Api, tenant: TenantContext, path: str, body: dict[str, Any]) -> httpx.Response:
    """Read, then replace what was read."""
    tag = (await api.http.get(path, headers=api.caller(tenant))).headers["etag"]
    return await api.http.put(path, json=body, headers={**api.caller(tenant), "If-Match": tag})


def test_an_item_is_created_read_changed_and_deactivated(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        path = await created(api, acme, ITEM)
        read = await api.http.get(path, headers=me)
        body = read.json()
        assert {name: body[name] for name in ITEM} == {**ITEM, "unit_cost": {"amount": "12.5"}}
        assert (body["active"], body["placeholder"], body["lifecycle_status"]) == (True, False, "active")
        assert (body["unit_price"], body["end_date"]) == (None, None)

        same = await change(api, acme, path, values(ITEM))
        assert same.status_code == 200 and same.headers["etag"] == read.headers["etag"]  # nothing changed
        changed = await change(api, acme, path, values(ITEM, description="Anvil XL", unit_cost=None))
        assert changed.status_code == 200, changed.text
        assert (changed.json()["description"], changed.json()["unit_cost"]) == ("Anvil XL", None)
        assert changed.json()["item_code"] == "A" and changed.headers["etag"] != read.headers["etag"]
        assert (await api.http.get(path, headers=me)).headers["etag"] == changed.headers["etag"]

        for _again in range(2):  # the second changes nothing
            assert (await api.http.delete(path, headers=me)).status_code == 204
        assert (await api.http.get(path, headers=me)).json()["active"] is False
        assert (await api.http.get("/v1/items?active=true", headers=me)).json()["items"] == []
        taken = await api.http.post("/v1/items", json=ITEM, headers=me)
        assert (taken.status_code, taken.json()["code"]) == (409, "entity_exists")

        versions = (await api.http.get(f"{path}/versions", headers=me)).json()["items"]
        assert [(v["description"], v["active"]) for v in versions] == [
            ("Anvil XL", False),
            ("Anvil XL", True),
            ("Anvil", True),
        ]
        assert versions[0]["valid_to"] is None and versions[1]["valid_to"] == versions[0]["valid_from"]
        back = await change(api, acme, path, values(ITEM))  # a change makes it active again
        assert back.json()["active"] is True

    with_catalog(tenants, scenario)


@pytest.mark.parametrize("dataset", list(ENTITIES))
def test_every_entity_has_the_same_operations(migrated: str, tenants: list[TenantContext], dataset: str) -> None:
    code, body = ENTITIES[dataset]

    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        paths = [await created(api, acme, {code: name, **body}, dataset) for name in ("C", "A", "B")]
        first = (await api.http.get(f"/v1/{dataset}?limit=2", headers=me)).json()
        rest = (await api.http.get(f"/v1/{dataset}?limit=2&cursor={first['next_cursor']}", headers=me)).json()
        assert [e[code] for e in first["items"] + rest["items"]] == ["A", "B", "C"] and rest["next_cursor"] is None
        found = (await api.http.get(f"/v1/{dataset}?code=C", headers=me)).json()["items"]
        assert [f"/v1/{dataset}/{e['id']}" for e in found] == paths[:1]
        assert {name: found[0][name] for name in body} == body
        text_field = "description" if dataset == "items" else "name"
        assert (await change(api, acme, paths[0], {**body, text_field: "New"})).json()[text_field] == "New"
        assert (await api.http.delete(paths[0], headers=me)).status_code == 204
        assert len((await api.http.get(f"{paths[0]}/versions", headers=me)).json()["items"]) == 3

    with_catalog(tenants, scenario)


def test_a_read_as_of_a_time_gives_the_version_valid_then(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        path = await created(api, acme, ITEM)
        await change(api, acme, path, values(ITEM, description="Second"))
        later = await created(api, acme, {**ITEM, "item_code": "B"})
        await api.http.delete(path, headers=me)
        deleted, second, first = (await api.http.get(f"{path}/versions", headers=me)).json()["items"]

        async def at(moment: str, target: str = path) -> httpx.Response:
            return await api.http.get(target, params={"as_of": moment}, headers=me)

        for version in (first, second, deleted):  # valid from its first instant
            read = await at(version["valid_from"])
            assert read.json() == {k: v for k, v in version.items() if k not in ("valid_to", "batch_id")}
            assert "etag" not in read.headers
        before = await at("2020-01-01T00:00:00Z")
        assert (before.status_code, before.json()["code"]) == (404, "entity_not_found")
        assert (await at(second["valid_from"], later)).status_code == 404  # it did not exist yet

        async def listed(moment: str, **more: str) -> list[tuple[str, str]]:
            page = await api.http.get("/v1/items", params={"as_of": moment, **more}, headers=me)
            return [(item["item_code"], item["description"]) for item in page.json()["items"]]

        assert await listed(first["valid_from"]) == [("A", "Anvil")]
        assert await listed(deleted["valid_from"]) == [("A", "Second"), ("B", "Anvil")]
        assert await listed(deleted["valid_from"], active="true") == [("B", "Anvil")]
        assert (await at("2026-01-01T00:00:00")).status_code == 422  # a time without its zone says nothing

    with_catalog(tenants, scenario)


def test_an_upload_and_an_edit_share_one_history(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        first = await committed(acme, items(("A", "Anvil"), ("B", "Bolt")))
        found = {item["item_code"]: item for item in (await api.http.get("/v1/items", headers=me)).json()["items"]}
        path = f"/v1/items/{found['A']['id']}"
        assert (await change(api, acme, path, {"description": "Edited", "uom": "UN"})).status_code == 200
        only_here = await created(api, acme, {"item_code": "C", "description": "Cog", "uom": "UN"})
        second = await committed(acme, items(("A", "Anvil"), ("B", "Bolt")))

        versions = (await api.http.get(f"{path}/versions", headers=me)).json()["items"]
        assert [(v["description"], v["batch_id"]) for v in versions] == [
            ("Anvil", str(second.id)),
            ("Edited", None),
            ("Anvil", str(first.id)),
        ]
        # The file replaces the dataset: a code it leaves out becomes inactive, wherever it came from.
        assert (await api.http.get(only_here, headers=me)).json()["active"] is False

    with_catalog(tenants, scenario)


def test_a_change_needs_the_version_it_was_made_from(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        path = await created(api, acme, ITEM)
        without = await api.http.put(path, json=values(ITEM), headers=me)
        assert (without.status_code, without.json()["code"]) == (428, "precondition_required")
        tag = (await api.http.get(path, headers=me)).headers["etag"]
        edits = [
            api.http.put(path, json=values(ITEM, description=name), headers={**me, "If-Match": tag})
            for name in ("One", "Two")
        ]
        answers = await asyncio.gather(*edits)  # both made from the same version: one wins, the other is told
        assert sorted(answer.status_code for answer in answers) == [200, 412]
        won = next(answer for answer in answers if answer.status_code == 200).json()["description"]
        assert (await api.http.get(path, headers=me)).json()["description"] == won
        assert len((await api.http.get(f"{path}/versions", headers=me)).json()["items"]) == 2

    with_catalog(tenants, scenario)


def test_one_code_is_created_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        bodies = [{**ITEM, "description": f"Copy {n}"} for n in range(4)]
        answers = await asyncio.gather(*(api.http.post("/v1/items", json=body, headers=me) for body in bodies))
        assert sorted(answer.status_code for answer in answers) == [201, 409, 409, 409]
        keyed = {**me, "Idempotency-Key": "item-b"}
        twice = [await api.http.post("/v1/items", json={**ITEM, "item_code": "B"}, headers=keyed) for _ in range(2)]
        assert [answer.status_code for answer in twice] == [201, 201]
        assert twice[0].json() == twice[1].json() and twice[1].headers["idempotent-replayed"] == "true"

    with_catalog(tenants, scenario)


@pytest.mark.parametrize(
    ("changes", "code", "named"),
    [
        ({"end_date": "2025-12-31"}, "invalid_dataset", "end_date (out_of_order)"),
        ({"item_code": " A"}, "invalid_dataset", "item_code (bad_code)"),
        ({"description": "   "}, "invalid_dataset", "description (empty_text)"),
        ({"unit_cost": {"amount": "9" * 400}}, "invalid_dataset", "unit_cost"),
        ({"attributes": {"a": "\x00"}}, "invalid_attributes", "NUL"),
        ({"unit_cost": {"amount": "-1"}}, "validation_failed", ""),
        ({"lifecycle_status": "gone"}, "validation_failed", ""),
        ({"tenant_id": "x"}, "validation_failed", ""),
    ],
)
def test_values_that_break_a_rule_are_refused(
    migrated: str, tenants: list[TenantContext], changes: dict[str, Any], code: str, named: str
) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        body = {**ITEM, "attributes": {"note": SENTINEL}, **changes}
        refused = await api.http.post("/v1/items", json=body, headers=api.caller(acme))
        assert (refused.status_code, refused.json()["code"]) == (422, code), refused.text
        assert named in refused.json()["detail"] and SENTINEL not in refused.text
        assert (await api.http.get("/v1/items", headers=api.caller(acme))).json()["items"] == []

    with_catalog(tenants, scenario)


def test_a_hierarchy_change_is_a_new_version(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        await created(api, acme, ITEM)
        first = await api.http.post(PRODUCT, json=TREE, headers=me)
        assert first.status_code == 201, first.text
        assert first.json() == {"hierarchy": "product", "version": 1}
        assert first.headers["location"] == f"{PRODUCT}/1"
        same = await api.http.post(PRODUCT, json={**TREE, "base_version": 1}, headers=me)
        assert (same.status_code, same.json()["version"]) == (200, 1)
        moved = {**TREE, "base_version": 1, "leaves": [{"member_code": "A", "node_code": "GLOBEX"}]}
        assert (await api.http.post(PRODUCT, json=moved, headers=me)).json()["version"] == 2

        # The first version still reads as it was.
        leaves = [(await api.http.get(f"{PRODUCT}/{n}/leaves", headers=me)).json()["items"] for n in (1, 2)]
        assert [page[0]["node_code"] for page in leaves] == ["ACME", "GLOBEX"]
        detail = (await api.http.get(f"{PRODUCT}/1", headers=me)).json()
        assert detail["levels"] == TREE["levels"]
        one = (await api.http.get(f"{PRODUCT}/1/nodes?limit=2", headers=me)).json()
        two = (await api.http.get(f"{PRODUCT}/1/nodes?limit=2&cursor={one['next_cursor']}", headers=me)).json()
        assert [(n["node_code"], n["parent_code"]) for n in one["items"] + two["items"]] == [
            ("ACME", "TOOLS"),
            ("GLOBEX", "TOOLS"),
            ("TOOLS", None),
        ]
        assert [v["version"] for v in (await api.http.get(PRODUCT, headers=me)).json()["items"]] == [2, 1]
        listed = (await api.http.get("/v1/hierarchies", headers=me)).json()["items"]
        assert [(h["hierarchy"], h["version"]) for h in listed] == [("product", 2)]
        missing = await api.http.get(f"{PRODUCT}/3/nodes", headers=me)
        assert (missing.status_code, missing.json()["code"]) == (404, "hierarchy_version_not_found")

    with_catalog(tenants, scenario)


def test_two_edits_of_one_version_do_not_overwrite_each_other(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        await created(api, acme, ITEM)
        trees = [{**TREE, "leaves": [{"member_code": "A", "node_code": node}]} for node in ("ACME", "GLOBEX")]
        answers = await asyncio.gather(*(api.http.post(PRODUCT, json=tree, headers=me) for tree in trees))
        assert sorted(answer.status_code for answer in answers) == [201, 409]
        refused = next(answer for answer in answers if answer.status_code == 409)
        assert refused.json()["code"] == "hierarchy_version_conflict"

    with_catalog(tenants, scenario)


def node(code: str, level: int, parent: str | None) -> dict[str, Any]:
    return {"node_code": code, "name": code, "level": level, "parent_code": parent}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"nodes": [node("ACME", 2, "GLOBEX"), node("GLOBEX", 2, "ACME")]}, "invalid_hierarchy"),  # a cycle
        ({"nodes": [node("ACME", 2, None)]}, "invalid_hierarchy"),  # its path stops below the top level
        ({"nodes": [node("ACME", 2, "NOPE")]}, "invalid_hierarchy"),
        ({"levels": [{"level": 1, "name": "SKU"}, {"level": 3, "name": "Category"}]}, "invalid_hierarchy"),
        ({"leaves": [{"member_code": "A", "node_code": "TOOLS"}]}, "invalid_hierarchy"),
        ({"leaves": [{"member_code": "GHOST", "node_code": "ACME"}]}, "invalid_hierarchy"),  # no such item
        ({"leaves": [{"member_code": "A", "node_code": n} for n in ("ACME", "GLOBEX")]}, "invalid_dataset"),
        ({"levels": [{"level": n, "name": str(n)} for n in range(1, 10)]}, "validation_failed"),  # nine levels
    ],
)
def test_a_broken_hierarchy_is_refused_and_adds_no_version(
    migrated: str, tenants: list[TenantContext], changes: dict[str, Any], code: str
) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        await created(api, acme, ITEM)
        refused = await api.http.post(PRODUCT, json={**TREE, **changes}, headers=me)
        assert (refused.status_code, refused.json()["code"]) == (422, code), refused.text
        assert "GHOST" not in refused.text and "ACME" not in refused.text
        assert (await api.http.get(PRODUCT, headers=me)).json()["items"] == []

    with_catalog(tenants, scenario)


def test_every_change_is_audited_without_values(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        path = await created(api, acme, {**ITEM, "description": SENTINEL})
        await change(api, acme, path, values(ITEM, description=f"{SENTINEL} 2"))
        await change(api, acme, path, values(ITEM, description=f"{SENTINEL} 2"))  # changes nothing: no event
        for _again in range(2):
            await api.http.delete(path, headers=me)
        for _again in range(2):  # the second is refused: no event
            await api.http.post(PRODUCT, json=TREE, headers=me)

        item_id = path.rsplit("/", 1)[1]
        (made,), (updated,), (gone,) = [
            await events(acme, f"master_data.{action}") for action in ("created", "updated", "deactivated")
        ]
        assert {(e.target_type, e.target_id) for e in (made, updated, gone)} == {("item", item_id)}
        assert updated.details == {"changed": "description"}
        (added,) = await events(acme, "hierarchy.version_added")
        assert (added.target_type, added.target_id) == ("hierarchy", "product")
        assert added.details == {"version": 1, "levels": 3, "nodes": 3, "leaves": 1}
        assert all(SENTINEL not in str(event) for event in (made, updated, gone, added))
        assert {event.actor_id for event in (made, updated, gone, added)} == {"user-1"}

    with_catalog(tenants, scenario)


def test_another_tenant_neither_reads_nor_changes_master_data(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, other: TenantContext) -> None:
        them = api.caller(other)
        for dataset, (code, body) in ENTITIES.items():
            path = await created(api, acme, {code: "A", **body}, dataset)
            requests = [
                api.http.get(path, headers=them),
                api.http.get(path, params={"as_of": "2100-01-01T00:00:00Z"}, headers=them),
                api.http.get(f"{path}/versions", headers=them),
                api.http.put(path, json=body, headers={**them, "If-Match": "*"}),
                api.http.delete(path, headers=them),
            ]
            assert [(await request).status_code for request in requests] == [404] * 5, dataset
            for query in ("", "?as_of=2100-01-01T00:00:00Z"):
                assert (await api.http.get(f"/v1/{dataset}{query}", headers=them)).json()["items"] == []
            assert (await api.http.get(path, headers=api.caller(acme))).json()["active"] is True
            await created(api, other, {code: "A", **body}, dataset)  # the code is free in the other tenant

        await api.http.post(PRODUCT, json=TREE, headers=api.caller(acme))
        for path in (f"{PRODUCT}/1", f"{PRODUCT}/1/nodes", f"{PRODUCT}/1/leaves"):
            assert (await api.http.get(path, headers=api.caller(acme))).status_code == 200
            assert (await api.http.get(path, headers=them)).status_code == 404
        for path in ("/v1/hierarchies", PRODUCT):
            assert (await api.http.get(path, headers=them)).json()["items"] == []

        # Below the routes, RLS: the API's role cannot write a row of another tenant either.
        for table, columns, row in (
            ("channels", "tenant_id, id, channel_code, name", "'X', 'X'"),
            ("hierarchies", "tenant_id, id, dimension", "'channel'"),
        ):
            statement = f"INSERT INTO catalog.{table} ({columns}) VALUES (:tenant, :id, {row})"  # noqa: S608
            async with runtime(API) as (work, _):
                with pytest.raises(Exception, match="row-level security"):
                    async with work.transaction(other) as connection:
                        await connection.execute(text(statement), {"tenant": acme.tenant_id, "id": uuid.uuid4()})

    with_catalog(tenants, scenario)


def test_writing_needs_the_permission_and_reading_any_role(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        path = await created(api, acme, ITEM)
        viewer, tenant_admin = api.caller(acme, VIEWER), api.caller(acme, ("tenant-admin",))
        refused = [
            api.http.post("/v1/items", json={**ITEM, "item_code": "B"}, headers=viewer),
            api.http.put(path, json=values(ITEM), headers={**viewer, "If-Match": "*"}),
            api.http.delete(path, headers=viewer),
            api.http.post(PRODUCT, json=TREE, headers=viewer),
            api.http.post(PRODUCT, json=TREE, headers=tenant_admin),  # loads data, does not configure hierarchies
        ]
        assert [(await request).status_code for request in refused] == [403] * 5
        for read in ("/v1/items", path, f"{path}/versions", "/v1/hierarchies", PRODUCT):
            assert (await api.http.get(read, headers=viewer)).status_code == 200
        assert (await api.http.delete(path, headers=tenant_admin)).status_code == 204

    with_catalog(tenants, scenario)


def test_the_api_cannot_delete_master_data_or_rewrite_its_past(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        await created(api, acme, ITEM)
        await api.http.post(PRODUCT, json=TREE, headers=api.caller(acme))
        for statement in (
            "DELETE FROM catalog.items",
            "DELETE FROM catalog.items_history",
            "UPDATE catalog.items_history SET description = 'x'",
            "DELETE FROM catalog.hierarchy_versions",
            "UPDATE catalog.hierarchy_nodes SET name = 'x'",
        ):
            async with runtime(API) as (work, _storage):
                with pytest.raises(Exception, match="permission denied"):
                    async with work.transaction(acme) as connection:
                        await connection.execute(text(statement))

    with_catalog(tenants, scenario)


def test_a_change_fills_in_a_placeholder(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api, acme: TenantContext, _: TenantContext) -> None:
        me = api.caller(acme)
        batch = await committed(acme, items(("A", "Anvil")))
        async with runtime(WORKER) as (work, _storage), work.transaction(acme) as connection:
            assert await catalog.add_placeholders_in(connection, acme, {"item_code": ["P"]}, batch_id=batch.id)
        (item,) = (await api.http.get("/v1/items?code=P", headers=me)).json()["items"]
        assert item["placeholder"] is True
        filled = await change(api, acme, f"/v1/items/{item['id']}", {"description": "P", "uom": "UN"})
        assert (filled.status_code, filled.json()["placeholder"]) == (200, False)

    with_catalog(tenants, scenario)
