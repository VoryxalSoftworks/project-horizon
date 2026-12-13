"""Data quality against what the tenant has, and the readiness score (issue #211), on a migrated throwaway
database and the local stack.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pyarrow as pa
import pytest
from test_data_quality import SMALL, report_of
from test_ingestion import ACTOR, new_tenant, runtime
from test_inventory_snapshots import SMALL as STOCK
from test_inventory_snapshots import body as balances_file
from test_inventory_snapshots import committed as committed_inventory
from test_master_data_commit import ITEMS, items
from test_upload_routes import VIEWER, Api, ingested, until, uploaded, with_api

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.core.db_roles import API, WORKER
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.modules.catalog import api as catalog
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.readiness import profile_snapshot
from horizon.modules.ingestion.domain.errors import BatchNotFound

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ADMIN_ROLE = ("tenant-admin",)
TODAY = datetime.now(UTC).date()  # ingestion and the API count days in UTC
THIS_WEEK = TODAY - timedelta(days=TODAY.weekday())
COMPARISONS = {"volume_anomaly", "distribution_shift", "stale_data"}
MONTHLY = ingestion.ColumnMapping(
    dataset="demand_history",
    columns={"item_code": "sku", "period_start": "month", "quantity": "qty"},
    constants={"observation_state": "observed"},
    grain=Grain(frozenset({"item_code"}), "month"),
)


def weekly(items: tuple[str, ...], weeks: range, quantity: int = 5) -> bytes:
    """A file with every item in every week, `0` being the current one and negative numbers before it."""
    lines = [f"{item},{THIS_WEEK + timedelta(weeks=week)},{quantity}" for item in items for week in weeks]
    return ("sku,week,qty\n" + "\n".join(lines) + "\n").encode()


def findings(report: dict[str, Any]) -> list[tuple[str, str, str | None, int]]:
    return [(f["rule"], f["severity"], f["column"], f["count"]) for f in report["findings"]]


async def load_items(context: TenantContext, *codes: str) -> None:
    rows = [{"item_code": code, "description": code, "uom": "UN", "lifecycle_status": "active"} for code in codes]
    items = pa.Table.from_pylist(rows, schema=arrow_schema(CONTRACTS["items"]))
    async with runtime(WORKER) as (work, _):
        await catalog.load_master_data(work, context, {"items": items}, actor=ACTOR)


async def set_severity(api: Api, context: TenantContext, severity: str, roles: tuple[str, ...] = ADMIN_ROLE) -> Any:  # noqa: ANN401
    body = {"referential_integrity": severity}
    return await api.http.put("/v1/dq-settings", json=body, headers=api.caller(context, roles))


async def readiness(api: Api, context: TenantContext) -> dict[str, Any]:
    response = await api.http.get("/v1/data-readiness", headers=api.caller(context, VIEWER))
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_blocking_integrity_quarantines_and_warning_validates(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> list[dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        await load_items(acme, "A")
        warned = await report_of(api, acme, weekly(("A", "B"), range(-2, 0)), SMALL)
        assert (await set_severity(api, acme, "blocking")).status_code == 200
        # B got a placeholder when the warned batch committed (#246): C is the unknown code now.
        blocked = await report_of(api, acme, weekly(("A", "C"), range(-3, 0)), SMALL)
        return [warned, blocked]

    warned, blocked = with_api(scenario)

    assert warned["status"] == "committed"
    assert findings(warned) == [("unknown_code", "warning", "item_code", 2)]
    assert blocked["status"] == "quarantined"
    assert ("unknown_code", "blocking", "item_code", 3) in findings(blocked)


def test_only_a_tenant_admin_changes_the_integrity_severity(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> tuple[Any, list[int], Any, Any, list[str]]:
        acme = await new_tenant(tenants, "acme")

        async def read() -> Any:  # noqa: ANN401
            return (await api.http.get("/v1/dq-settings", headers=api.caller(acme, VIEWER))).json()

        default = await read()
        refused = [
            (await set_severity(api, acme, "blocking", roles)).status_code for roles in (VIEWER, ("planning-admin",))
        ]
        invalid = (await set_severity(api, acme, "info")).status_code
        for _ in range(2):  # the second time changes nothing and records nothing
            assert (await set_severity(api, acme, "blocking")).status_code == 200
        changed = await read()
        async with runtime(API) as (work, _), work.transaction(acme) as conn:
            result = await conn.exec_driver_sql("SELECT action FROM audit.events WHERE action = 'dq_settings.changed'")
            actions = [row[0] for row in result]
        return default, [*refused, invalid], changed, None, actions

    default, refused, changed, _, actions = with_api(scenario)

    assert default == {"referential_integrity": "warning"}
    assert refused == [403, 403, 422]
    assert changed == {"referential_integrity": "blocking"}
    assert actions == ["dq_settings.changed"]


def test_only_committed_batches_count_as_history(migrated: str, tenants: list[TenantContext]) -> None:
    """A quarantined batch of 20 rows must not make the next one of 2 rows look small."""

    async def scenario(api: Api) -> list[dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        future = weekly(("A",), range(1, 21))  # quarantined, but its grain holds, so it leaves a profile
        return [await report_of(api, acme, body, SMALL) for body in (future, weekly(("A",), range(-2, 0)))]

    quarantined, committed = with_api(scenario)

    assert quarantined["status"] == "quarantined"
    assert committed["status"] == "committed"
    assert not COMPARISONS & {f["rule"] for f in committed["findings"]}


def test_the_first_batch_of_each_grain_and_dataset_has_no_comparison_findings(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> list[dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        many = tuple(f"I{n}" for n in range(10))
        first = await report_of(api, acme, weekly(many, range(-30, -20)), SMALL)
        monthly = await report_of(api, acme, b"sku,month,qty\nA,2024-01-01,900\n", MONTHLY)
        small = await report_of(api, acme, weekly(("I0",), range(-20, -19), quantity=999), SMALL)
        return [first, monthly, small]

    first, monthly, small = with_api(scenario)

    assert first["findings"] == [] and monthly["findings"] == []
    assert small["status"] == "committed"  # warnings only
    assert findings(small) == [
        ("volume_anomaly", "warning", None, 1),
        ("distribution_shift", "warning", "period_start", 1),
        ("stale_data", "warning", "period_start", 20),
    ]


def test_a_committed_upload_gets_a_readiness_score_with_its_parts_through_the_api(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> dict[str, Any]:
        acme = await new_tenant(tenants, "acme")
        await load_items(acme, "A", "B")
        await report_of(api, acme, weekly(("A", "B"), range(-51, 1)), SMALL)
        return await until(lambda: readiness(api, acme), lambda body: body["score"] is not None)

    body = with_api(scenario)

    assert body["score"] == 85  # one year of the two that count; everything else complete
    [grain] = body["grains"]
    assert grain["grain"] == {"keys": ["item_code"], "bucket": "week"}
    assert grain["score"] == 85 and grain["version"] == 1
    assert [(part["name"], part["weight"], part["value"]) for part in grain["parts"]] == [
        ("history_length", 30, 0.5),
        ("coverage", 25, 1.0),
        ("gaps", 25, 1.0),
        ("freshness", 20, 1.0),
    ]
    assert (grain["series"], grain["periods"], grain["missing"]) == (2, 104, 0)
    assert (grain["items_with_history"], grain["active_items"]) == (2, 2)
    assert grain["last_period"] == THIS_WEEK.isoformat()


def test_the_score_is_of_the_latest_committed_grain(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> dict[str, Any]:
        acme = await new_tenant(tenants, "acme")
        await report_of(api, acme, b"sku,month,qty\nA,2024-01-01,900\n", MONTHLY)
        await report_of(api, acme, weekly(("A",), range(-51, 1)), SMALL)
        return await until(lambda: readiness(api, acme), lambda body: len(body["grains"]) == 2)

    body = with_api(scenario)

    assert [grain["grain"]["bucket"] for grain in body["grains"]] == ["week", "month"]
    assert body["score"] == body["grains"][0]["score"]


def test_a_tenant_without_demand_history_has_no_score(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> dict[str, Any]:
        return await readiness(api, await new_tenant(tenants, "acme"))

    body = with_api(scenario)

    assert body["score"] is None and body["grains"] == []


def test_no_other_tenant_reads_or_writes_settings_profiles_or_readiness(
    migrated: str, tenants: list[TenantContext]
) -> None:
    tables = ("dq_settings", "dq_batch_profiles", "dq_readiness")

    async def scenario(api: Api) -> tuple[list[dict[str, int]], Any, Any, list[str], str]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        assert (await set_severity(api, acme, "blocking")).status_code == 200
        await report_of(api, acme, weekly(("A",), range(-4, 0)), SMALL)
        await until(lambda: readiness(api, acme), lambda body: body["score"] is not None)
        theirs = await readiness(api, globex)
        default = (await api.http.get("/v1/dq-settings", headers=api.caller(globex, VIEWER))).json()
        counts: list[dict[str, int]] = []
        refused: list[str] = []
        async with runtime(WORKER) as (work, _):
            for context in (acme, globex):
                async with work.transaction(context) as conn:
                    counts.append(
                        {
                            table: (await conn.exec_driver_sql(f"SELECT count(*) FROM ingestion.{table}")).scalar_one()  # noqa: S608 - fixed names
                            for table in tables
                        }
                    )
        async with runtime(API) as (work, _):
            write = f"INSERT INTO ingestion.dq_settings VALUES ('{acme.tenant_id}', 'warning', now())"  # noqa: S608
            try:
                async with work.transaction(globex) as conn:
                    await conn.exec_driver_sql(write)
            except Exception as error:
                refused.append(type(error.__cause__.__cause__ or error).__name__)  # type: ignore[union-attr]
            async with work.transaction(globex) as conn:
                await conn.exec_driver_sql("UPDATE ingestion.dq_settings SET referential_integrity = 'warning'")
            async with work.transaction(acme) as conn:
                result = await conn.exec_driver_sql("SELECT referential_integrity FROM ingestion.dq_settings")
                kept = result.scalar_one()
        return counts, theirs, default, refused, kept

    counts, theirs, default, refused, kept = with_api(scenario)

    assert counts[0] == {"dq_settings": 1, "dq_batch_profiles": 1, "dq_readiness": 1}
    assert counts[1] == dict.fromkeys(tables, 0)
    assert theirs["score"] is None and theirs["grains"] == []
    assert default == {"referential_integrity": "warning"}
    assert refused == [asyncpg.InsufficientPrivilegeError.__name__]
    assert kept == "blocking"


def test_history_follows_the_order_of_commits_and_reaches_past_the_last_8_batches(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> tuple[dict[str, Any], dict[str, Any]]:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        # acme: the second file replaces the first; the history is what the second says
        for quantity in (500, 10):
            await report_of(api, acme, weekly(("A",), range(-16, -4), quantity), SMALL)
        same = await report_of(api, acme, weekly(("A",), range(-4, -3), quantity=10), SMALL)
        # globex: the 12 weeks to compare with are older than its last 8 files, which correct an old week
        await report_of(api, globex, weekly(("A",), range(-16, -4), quantity=10), SMALL)
        for _ in range(8):
            await report_of(api, globex, weekly(("A",), range(-40, -39), quantity=10), SMALL)
        different = await report_of(api, globex, weekly(("A",), range(-4, -3), quantity=50), SMALL)
        return same, different

    same, different = with_api(scenario)

    assert "distribution_shift" not in {f["rule"] for f in same["findings"]}
    assert "distribution_shift" in {f["rule"] for f in different["findings"]}


def test_a_snapshot_that_cannot_be_profiled_stays_committed(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object) -> None:
        raise BatchNotFound("no such batch")  # an ingestion error: the activity does not retry it

    monkeypatch.setattr("horizon.modules.ingestion.workflows.uploads.profile_snapshot", broken)

    async def scenario(api: Api) -> tuple[dict[str, Any], str, dict[str, Any]]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, weekly(("A",), range(-4, 0)))
        batch = await ingested(api, acme, upload["id"], SMALL)
        client = await connect(load_settings())
        handle = client.get_workflow_handle(f"t-{acme.tenant_id}:upload-stage:{upload['id']}")
        result: str = await asyncio.wait_for(handle.result(), timeout=60)
        return batch, result, await readiness(api, acme)

    batch, result, body = with_api(scenario)

    assert (batch["status"], result) == ("committed", "committed")
    assert body["score"] is None


def test_an_inventory_snapshot_adds_no_readiness_score(migrated: str, tenants: list[TenantContext]) -> None:
    """The workflow profiles every committed batch; only demand history has a score."""

    async def scenario() -> list[ingestion.GrainReadiness]:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed_inventory(acme, balances_file(("A", THIS_WEEK.isoformat(), 5)))
        async with runtime(WORKER) as (work, storage):
            await profile_snapshot(work, storage, acme, snapshot.batch_id)
            return await ingestion.get_readiness(work, acme, today=TODAY)

    assert asyncio.run(scenario()) == []


def test_a_master_data_batch_is_compared_by_volume_alone(migrated: str, tenants: list[TenantContext]) -> None:
    """Master data has no periods, so its committed batches only say how long the list usually is."""

    async def scenario(api: Api) -> dict[str, Any]:
        acme = await new_tenant(tenants, "acme")
        await report_of(api, acme, items(*((f"I{n}", f"Item {n}") for n in range(10))), ITEMS)
        return await report_of(api, acme, items(("I0", "Item 0"), ("I1", "Item 1")), ITEMS)

    report = with_api(scenario)

    assert report["status"] == "committed"
    assert findings(report) == [("volume_anomaly", "warning", None, 2)]  # the count is the batch's rows


def test_an_inventory_batch_is_compared_with_the_stock_committed_before_it(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> dict[str, Any]:
        acme = await new_tenant(tenants, "acme")
        weeks = [("A", (THIS_WEEK + timedelta(weeks=week)).isoformat(), 10) for week in range(-6, 0)]
        await report_of(api, acme, balances_file(*weeks), STOCK)
        return await report_of(api, acme, balances_file(("A", THIS_WEEK.isoformat(), 500)), STOCK)

    report = with_api(scenario)

    assert report["status"] == "committed"
    assert [finding for finding in findings(report) if finding[0] in COMPARISONS] == [
        ("volume_anomaly", "warning", None, 1),
        ("distribution_shift", "warning", "snapshot_date", 1),
    ]
