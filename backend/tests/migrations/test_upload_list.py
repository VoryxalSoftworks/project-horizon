"""Finding uploads again (issue #394): the tenant's list, newest first, each with the batch it was ingested as, and the
datasets a file can be mapped to. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

from typing import Any

import pytest
from test_data_quality import SMALL
from test_ingestion import new_tenant
from test_upload_routes import CSV, VIEWER, Api, ingested, uploaded, with_api

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.tenancy import TenantContext

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

SALES = b"sku,week,qty\nA,2026-01-05,1\nA,2026-01-12,2\n"


async def requested(api: Api, context: TenantContext, name: str) -> str:
    body = {"filename": name, "content_type": CSV, "size": 10}
    response = await api.http.post("/v1/uploads", json=body, headers=api.caller(context))
    assert response.status_code == 201, response.text
    return str(response.json()["upload_id"])


async def listed(api: Api, context: TenantContext, **params: str) -> dict[str, Any]:
    response = await api.http.get("/v1/uploads", params=params, headers=api.caller(context, VIEWER))
    assert response.status_code == 200, response.text
    return dict(response.json())


def test_uploads_are_listed_newest_first_a_page_at_a_time(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        made = [await requested(api, acme, f"{number}.csv") for number in range(3)]
        await requested(api, globex, "theirs.csv")

        first = await listed(api, acme, limit="2")
        rest = await listed(api, acme, limit="2", cursor=first["next_cursor"])

        assert [one["id"] for one in first["items"] + rest["items"]] == made[::-1]
        assert rest["next_cursor"] is None
        assert {one["status"] for one in first["items"]} == {"awaiting_file"}
        assert [one["batch"] for one in first["items"]] == [None, None]

    with_api(scenario)


def test_an_upload_names_the_batch_it_was_ingested_as(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, SALES)
        assert upload["batch"] is None
        batch = await ingested(api, acme, upload["id"], SMALL)

        read = await api.http.get(f"/v1/uploads/{upload['id']}", headers=api.caller(acme, VIEWER))
        (item,) = (await listed(api, acme))["items"]

        expected = {"id": batch["id"], "dataset": "demand_history", "status": batch["status"]}
        assert read.json()["batch"] == item["batch"] == expected

    with_api(scenario)


def test_the_datasets_are_the_canonical_contracts(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        response = await api.http.get("/v1/datasets", headers=api.caller(acme, VIEWER))
        assert response.status_code == 200, response.text
        found = {one["name"]: one for one in response.json()["datasets"]}

        assert list(found) == list(CONTRACTS)
        for name, contract in CONTRACTS.items():
            columns = [(c["name"], c["type"], c["required"], tuple(c["allowed"])) for c in found[name]["columns"]]
            assert columns == [(c.name, c.type, c.required, c.allowed) for c in contract.columns]
            assert (found[name]["grain"] is None) == (contract.fact is None)
        grain = found["demand_history"]["grain"]
        assert (grain["period"], grain["required_keys"]) == ("period_start", ["item_code"])
        assert "channel_code" in grain["keys"] and grain["buckets"] == ["day", "week", "month"]

    with_api(scenario)


def test_a_viewer_reads_uploads_and_cannot_make_or_change_one(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        upload_id = await requested(api, acme, "a.csv")
        viewer = api.caller(acme, VIEWER)
        mapping = {"columns": {"item_code": "sku"}}
        tried = [
            await api.http.post(
                "/v1/uploads", json={"filename": "b.csv", "content_type": CSV, "size": 1}, headers=viewer
            ),
            await api.http.post(f"/v1/uploads/{upload_id}:complete", headers=viewer),
            await api.http.put(f"/v1/uploads/{upload_id}/mappings/items", json=mapping, headers=viewer),
            await api.http.post(f"/v1/uploads/{upload_id}:ingest", json={"dataset": "items"}, headers=viewer),
        ]

        assert [response.status_code for response in tried] == [403] * 4
        assert len((await listed(api, acme))["items"]) == 1

    with_api(scenario)
