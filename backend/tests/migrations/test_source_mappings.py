"""Source mappings and signed job plans end to end (issue #507), on a migrated throwaway database: a tenant admin writes
and approves through the real API, the agent asks the real gateway, and a batch replaces the window it declares.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from agent_certs import TestCA
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_der_public_key
from test_agent_admin import revoke, with_both
from test_agent_enrolment import ADMIN_ROLE, actions, enrol
from test_ingestion import new_tenant, runtime
from test_ingestion_gateway import Gateway, agent_ca, enrolled, sent, x509_agent
from test_upload_routes import VIEWER, Api, until

from horizon.core.db_roles import API, INGEST, WORKER
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.lake import PARQUET
from horizon.core.tenancy import TenantContext
from horizon.modules.ingestion import api as ingestion

__all__ = ["agent_ca"]  # a fixture
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Tenants = list[TenantContext]
Connect = Callable[[str, str], Any]
Rows = dict[tuple[str, date], float]
MONDAY = date(2026, 1, 5)


def column(name: str) -> dict[str, str]:
    return {"kind": "column", "value": name}


SALES: dict[str, Any] = {
    "source": "erp",
    "dataset": "demand_history",
    "relation": {"schema": "dbo", "name": "SD2010"},
    "columns": {
        "period_start": column("D2_EMISSAO"),
        "item_code": column("D2_COD"),
        "quantity": {"kind": "sum", "value": "D2_QUANT"},
        "observation_state": {"kind": "constant", "value": "observed"},
    },
    "grain": {"keys": ["item_code"], "bucket": "week"},
    "watermark": {"column": "S_T_A_M_P_", "kind": "time"},
    "history_from": "2026-01-05",
    "schedule": {"daily_at": "02:00"},
}


STOCK: dict[str, Any] = {
    "source": "erp",
    "dataset": "inventory_snapshot",
    "relation": {"schema": "dbo", "name": "SB2010"},
    "columns": {
        "snapshot_date": {"kind": "today"},
        "item_code": column("B2_COD"),
        "location_code": column("B2_FILIAL"),
        "on_hand": {"kind": "sum", "value": "B2_QATU"},
    },
    "grain": {"keys": ["item_code", "location_code"], "bucket": "day"},
    "schedule": {"every_minutes": 60},
}


class Admin:
    """A tenant admin at the API."""

    def __init__(self, api: Api, context: TenantContext, roles: tuple[str, ...] = ADMIN_ROLE) -> None:
        self.api, self.headers = api, api.caller(context, roles)

    async def post(self, path: str, body: Any = None) -> httpx.Response:  # noqa: ANN401
        return await self.api.http.post(f"/v1{path}", json=body, headers=self.headers)

    async def get(self, path: str, **params: Any) -> dict[str, Any]:  # noqa: ANN401
        answer = await self.api.http.get(f"/v1{path}", params=params, headers=self.headers)
        assert answer.status_code == 200, answer.text
        return answer.json()  # type: ignore[no-any-return]

    async def ok(self, path: str, body: Any = None) -> dict[str, Any]:  # noqa: ANN401
        answer = await self.post(path, body)
        assert answer.status_code in (200, 201), answer.text
        return answer.json()  # type: ignore[no-any-return]

    async def mapping(self, agent: x509.Certificate, mapping: dict[str, Any] = SALES, name: str = "sales") -> str:
        body = {"name": name, "agent_id": x509_agent(agent), "mapping": mapping}
        return str((await self.ok("/source-mappings", body))["id"])

    async def approve(self, mapping_id: str, version: int = 1) -> dict[str, Any]:
        return await self.ok(f"/source-mappings/{mapping_id}/versions/{version}:approve")


async def plan_of(gateway: Gateway, agent: x509.Certificate, known: int | None = None) -> httpx.Response:
    params = {} if known is None else {"known": known}
    return await gateway.http.get("/agent/v1/plan", params=params, headers=gateway.as_agent(agent))


def read_plan(answer: httpx.Response) -> dict[str, Any]:
    """The document, checked as an agent checks it."""
    assert answer.status_code == 200, answer.text
    body = answer.json()
    key = load_der_public_key(base64.b64decode(body["public_key"]))
    assert isinstance(key, ec.EllipticCurvePublicKey)
    signature = base64.b64decode(body["signature"])
    key.verify(signature, ingestion.signed_bytes(body["document"]), ec.ECDSA(hashes.SHA256()))
    document = json.loads(body["document"])
    assert document["version"] == body["version"]
    return document  # type: ignore[no-any-return]


def as_parquet(rows: Rows) -> bytes:
    columns = {
        "item_code": pa.array([item for item, _ in rows], pa.string()),
        "period_start": pa.array([day for _, day in rows], pa.date32()),
        "quantity": pa.array(list(rows.values()), pa.float64()),
    }
    table = pa.table(columns)
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    return buffer.getvalue()


async def ingest(
    gateway: Gateway, agent: x509.Certificate, rows: Rows, job: dict[str, Any], dataset: str = "demand_history"
) -> httpx.Response:
    upload = await sent(gateway, agent, as_parquet(rows), PARQUET)
    assert upload["status"] == "inspected", upload
    body = {"dataset": dataset, "job": job}
    url = f"/agent/v1/uploads/{upload['id']}:ingest"
    return await gateway.http.post(url, json=body, headers=gateway.as_agent(agent))


async def ended(gateway: Gateway, agent: x509.Certificate, started: httpx.Response) -> dict[str, Any]:
    assert started.status_code == 202, started.text

    async def read() -> dict[str, Any]:
        url = f"/agent/v1/batches/{started.json()['id']}"
        return (await gateway.http.get(url, headers=gateway.as_agent(agent))).json()  # type: ignore[no-any-return]

    return await until(read, lambda b: b["status"] not in ("staging", "staged", "validated"))


def job(mapping_id: str, first: date, last: date, version: int = 1) -> dict[str, Any]:
    window = {"first": first.isoformat(), "last": last.isoformat()}
    return {"mapping_id": mapping_id, "version": version, "window": window}


async def history(context: TenantContext) -> Rows:
    async with runtime(WORKER) as (work, storage):
        snapshot = await ingestion.latest_demand_snapshot(
            work,
            context,
            ingestion.ColumnMapping.from_dict(GRAIN).grain,  # type: ignore[arg-type]
        )
        assert snapshot is not None
        parts = [part async for part in ingestion.read_snapshot(storage, context, snapshot)]
    return {(r["item_code"], r["period_start"]): r["quantity"] for part in parts for r in part.to_pylist()}


GRAIN = {"dataset": "demand_history", "columns": {}, "constants": {}, "options": {}, "grain": SALES["grain"]}


def test_only_an_approved_version_is_served(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent, other = await enrolled(agent_ca, acme), await enrolled(agent_ca, acme, "plant 2")
        admin = Admin(api, acme)
        mapping_id = await admin.mapping(agent)
        draft = (await admin.get("/source-mappings"))["items"][0]
        assert (draft["status"], draft["approved_version"], draft["last_run"]) == ("draft", None, None)
        nothing = await plan_of(gateway, agent)
        assert (nothing.status_code, nothing.json()["code"]) == (404, "agent_plan_not_found")

        await admin.approve(mapping_id)
        first = read_plan(await plan_of(gateway, agent))
        assert (first["tenant_id"], first["agent_id"]) == (str(acme.tenant_id), x509_agent(agent))
        assert [(j["mapping_id"], j["version"], j["approval"]) for j in first["jobs"]] == [(mapping_id, 1, 1)]
        assert first["jobs"][0]["mapping"]["relation"] == SALES["relation"]
        assert (await plan_of(gateway, agent, first["version"])).status_code == 204
        assert (await plan_of(gateway, other)).status_code == 404  # another agent of the tenant

        changed = {**SALES, "relation": {"schema": "dbo", "name": "SC6010"}}
        versions = f"/source-mappings/{mapping_id}/versions"
        assert (await admin.ok(versions, changed))["version"] == 2
        assert (await admin.ok(versions, changed))["version"] == 2  # the same content again
        assert (await plan_of(gateway, agent, first["version"])).status_code == 204  # not approved: not served
        await admin.approve(mapping_id, 2)
        second = read_plan(await plan_of(gateway, agent, first["version"]))
        assert second["version"] > first["version"]
        assert [(j["version"], j["approval"]) for j in second["jobs"]] == [(2, 2)]
        await admin.approve(mapping_id, 1)  # back to an earlier one
        assert read_plan(await plan_of(gateway, agent))["jobs"][0]["mapping"]["relation"]["name"] == "SD2010"

        paused = await admin.ok(f"/source-mappings/{mapping_id}:pause")
        assert paused["status"] == "paused"
        assert read_plan(await plan_of(gateway, agent))["jobs"] == []
        assert (await admin.post(f"{versions}/3:approve")).json()["code"] == "source_mapping_not_found"
        done = ("created", "approved", "changed", "approved", "approved", "paused")
        assert await actions(acme, uuid.UUID(mapping_id)) == [f"source_mapping.{what}" for what in done]

    with_both(agent_ca, scenario)


def test_a_version_never_changes(migrated: str, tenants: Tenants, agent_ca: TestCA, connect: Connect) -> None:
    """Neither runtime role can: the database refuses it."""

    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        admin = Admin(api, acme)
        await admin.approve(await admin.mapping(agent))
        before = await admin.get(f"/source-mappings/{(await admin.get('/source-mappings'))['items'][0]['id']}/versions")
        for role, statement in (
            (API, "UPDATE ingestion.source_mapping_versions SET mapping = '{}'"),
            (API, "UPDATE ingestion.source_mapping_versions SET sha256 = repeat('a', 64)"),
            (API, "UPDATE ingestion.source_mappings SET agent_id = gen_random_uuid()"),
            (API, "DELETE FROM ingestion.source_mapping_versions"),
            (INGEST, "UPDATE ingestion.source_mapping_versions SET mapping = '{}'"),
            (INGEST, "UPDATE ingestion.source_mappings SET status = 'active'"),
            (INGEST, "UPDATE ingestion.agent_plans SET document = '{}'"),
            (INGEST, "INSERT INTO ingestion.agent_plans SELECT * FROM ingestion.agent_plans"),
            (WORKER, "SELECT count(*) FROM ingestion.agent_plans"),
        ):
            connection = await connect(role, migrated)
            try:
                async with connection.transaction():
                    await connection.execute("SELECT set_config('app.tenant_id', $1, true)", str(acme.tenant_id))
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await connection.execute(statement)
            except asyncpg.InFailedSQLTransactionError:
                pass
            finally:
                await connection.close()
        after = await admin.get(f"/source-mappings/{(await admin.get('/source-mappings'))['items'][0]['id']}/versions")
        assert after == before

    with_both(agent_ca, scenario)


def test_who_may_approve_and_what_is_refused(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        agent, second = await enrolled(agent_ca, acme), await enrolled(agent_ca, acme, "plant 2")
        admin, viewer = Admin(api, acme), Admin(api, acme, VIEWER)
        mapping_id = await admin.mapping(agent)
        approval = f"/source-mappings/{mapping_id}/versions/1:approve"
        assert (await viewer.post(approval)).json()["code"] == "forbidden"
        assert (await Admin(api, globex).post(approval)).json()["code"] == "source_mapping_not_found"
        assert len((await viewer.get("/source-mappings"))["items"]) == 1

        await admin.approve(mapping_id)
        same = await admin.mapping(second, {**SALES, "relation": {"schema": "dbo", "name": "SC6010"}}, "orders")
        conflict = await admin.post(f"/source-mappings/{same}/versions/1:approve")
        assert (conflict.status_code, conflict.json()["code"]) == (409, "source_mapping_conflict")
        assert (await plan_of(gateway, second)).status_code == 404  # nothing of the refused approval stays
        daily = {**SALES, "grain": {"keys": ["item_code"], "bucket": "day"}}
        await admin.approve(await admin.mapping(second, daily, "daily"))  # another grain
        await admin.ok(f"/source-mappings/{mapping_id}:pause")
        await admin.approve(same)

        for body, code in (
            ({**SALES, "sql": "SELECT 1"}, "validation_failed"),
            ({**SALES, "relation": {"schema": "dbo", "name": "A; DROP TABLE B"}}, "invalid_source_mapping"),
        ):
            sent_body = {"name": "x", "agent_id": x509_agent(agent), "mapping": body}
            assert (await admin.post("/source-mappings", sent_body)).json()["code"] == code
        theirs = {"name": "x", "agent_id": x509_agent(await enrolled(agent_ca, globex)), "mapping": SALES}
        assert (await admin.post("/source-mappings", theirs)).json()["code"] == "agent_not_found"

        await revoke(api, acme, uuid.UUID(x509_agent(agent)))
        assert (await admin.post(approval)).json()["code"] == "invalid_agent"

    with_both(agent_ca, scenario)


def test_an_approval_that_cannot_be_signed_changes_nothing(
    migrated: str, tenants: Tenants, agent_ca: TestCA, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        admin = Admin(api, acme)
        mapping_id = await admin.mapping(agent)

        async def down(*_: object) -> None:
            raise ingestion.AgentPlansUnavailable("down")

        with monkeypatch.context() as patched:
            patched.setattr(ingestion.PlanSigner, "sign", down)
            refused = await admin.post(f"/source-mappings/{mapping_id}/versions/1:approve")
        assert (refused.status_code, refused.json()["code"]) == (503, "agent_plans_unavailable")
        assert (await admin.get("/source-mappings"))["items"][0]["status"] == "draft"
        assert (await plan_of(gateway, agent)).status_code == 404
        await admin.approve(mapping_id)

    with_both(agent_ca, scenario)


def test_approvals_at_once_leave_one_plan_with_all_of_them(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        admin = Admin(api, acme)
        grains = [{**SALES, "grain": {"keys": ["item_code"], "bucket": bucket}} for bucket in ("day", "week", "month")]
        grains[2]["history_from"] = "2026-01-01"
        made = [await admin.mapping(agent, one, f"m{n}") for n, one in enumerate(grains)]

        await asyncio.gather(*(admin.approve(one) for one in made))

        plan = read_plan(await plan_of(gateway, agent))
        assert {j["mapping_id"] for j in plan["jobs"]} == set(made)

    with_both(agent_ca, scenario)


def test_a_period_that_lost_its_rows_is_emptied(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        admin = Admin(api, acme)
        mapping_id = await admin.mapping(agent)
        await admin.approve(mapping_id)
        weeks = [MONDAY + timedelta(weeks=n) for n in range(12)]
        everything: Rows = {(item, week): 1.0 for item in ("A", "B") for week in weeks}
        first = await ended(
            gateway, agent, await ingest(gateway, agent, everything, job(mapping_id, weeks[0], weeks[-1]))
        )
        assert first["status"] == "committed", first

        # The source deleted every row of weeks 2, 3, 8 and 9, the ends of what is read again.
        left: Rows = {("A", weeks[5]): 7.0}
        again = await ingest(gateway, agent, left, job(mapping_id, weeks[2], weeks[9]))
        batch = await ended(gateway, agent, again)
        assert batch["status"] == "committed", batch
        kept = {key: value for key, value in everything.items() if not weeks[2] <= key[1] <= weeks[9]}
        assert await history(acme) == {**kept, **left}
        shown = await admin.get(f"/batches/{batch['id']}")
        window = {"first": weeks[2].isoformat(), "last": weeks[9].isoformat()}
        assert shown["source"] == {"mapping_id": mapping_id, "version": 1, "window": window}

        outside = await ingest(
            gateway,
            agent,
            {("A", weeks[1]): 9.0, ("A", weeks[4]): 9.0},
            job(mapping_id, weeks[2], weeks[9]),
        )
        batch = await ended(gateway, agent, outside)
        assert batch["status"] == "quarantined"
        report = await admin.get(f"/batches/{batch['id']}/dq-report")
        assert [(f["rule"], f["count"]) for f in report["findings"] if f["severity"] == "blocking"] == [
            ("outside_window", 1)
        ]
        assert await history(acme) == {**kept, **left}

    with_both(agent_ca, scenario)


def test_a_batch_is_only_of_a_job_that_is_approved_now(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent, other = await enrolled(agent_ca, acme), await enrolled(agent_ca, acme, "plant 2")
        admin = Admin(api, acme)
        mapping_id = await admin.mapping(agent)
        await admin.ok(f"/source-mappings/{mapping_id}/versions", {**SALES, "history_from": "2026-01-12"})
        rows: Rows = {("A", MONDAY): 1.0}
        good = job(mapping_id, MONDAY, MONDAY)

        async def code(by: x509.Certificate, one: dict[str, Any], dataset: str = "demand_history") -> tuple[int, str]:
            answer = await ingest(gateway, by, rows, one, dataset)
            return answer.status_code, answer.json().get("code", "")

        refused = (409, "job_not_approved")
        assert await code(agent, good) == refused  # a draft
        await admin.approve(mapping_id)
        assert await code(other, good) == refused  # another agent's
        assert await code(agent, {**good, "version": 2}) == refused  # not the approved version
        assert await code(agent, good, "inventory_snapshot") == refused
        assert await code(agent, {**good, "window": None}) == (422, "invalid_window")
        tuesday = MONDAY + timedelta(days=1)
        assert await code(agent, job(mapping_id, tuesday, tuesday)) == (422, "invalid_window")
        both = {"dataset": "demand_history", "mapping_id": str(uuid.uuid4()), "job": good}
        url = f"/agent/v1/uploads/{uuid.uuid4()}:ingest"
        assert (await gateway.http.post(url, json=both, headers=gateway.as_agent(agent))).status_code == 422

        started = await ingest(gateway, agent, rows, good)
        assert (await ended(gateway, agent, started))["status"] == "committed"
        url = f"/agent/v1/uploads/{started.json()['upload_id']}:ingest"
        wider = {"dataset": "demand_history", "job": job(mapping_id, MONDAY, MONDAY + timedelta(weeks=3))}
        same = await gateway.http.post(
            url, json={"dataset": "demand_history", "job": good}, headers=gateway.as_agent(agent)
        )
        assert (same.status_code, same.json()["id"]) == (202, started.json()["id"])
        changed = await gateway.http.post(url, json=wider, headers=gateway.as_agent(agent))
        assert (changed.status_code, changed.json()["code"]) == (409, "already_ingested")

        await admin.ok(f"/source-mappings/{mapping_id}:pause")
        assert await code(agent, good) == refused

    with_both(agent_ca, scenario)


def test_a_batch_whose_start_failed_goes_on_whatever_happened_to_its_mapping(
    migrated: str, tenants: Tenants, agent_ca: TestCA, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Or it would stay `staging` for good, and count against the tenant's open uploads."""

    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        admin = Admin(api, acme)
        mapping_id = await admin.mapping(agent)
        await admin.approve(mapping_id)
        upload = await sent(gateway, agent, as_parquet({("A", MONDAY): 1.0}), PARQUET)
        url, headers = f"/agent/v1/uploads/{upload['id']}:ingest", gateway.as_agent(agent)
        body = {"dataset": "demand_history", "job": job(mapping_id, MONDAY, MONDAY)}

        async def down(*_: object) -> None:
            raise WorkflowsUnavailable("down")

        with monkeypatch.context() as patched:
            patched.setattr(ingestion.TemporalStarter, "start_staging", down)
            assert (await gateway.http.post(url, json=body, headers=headers)).status_code == 503
        await admin.ok(f"/source-mappings/{mapping_id}:pause")

        again = await gateway.http.post(url, json=body, headers=headers)
        assert (await ended(gateway, agent, again))["status"] == "committed"
        wider = {**body, "job": job(mapping_id, MONDAY, MONDAY + timedelta(weeks=1))}
        assert (await gateway.http.post(url, json=wider, headers=headers)).status_code == 409

    with_both(agent_ca, scenario)


def test_a_window_with_no_row_at_all_changes_nothing(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    """A lost right or a broken view answers no rows too: that must not erase history."""

    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        admin = Admin(api, acme)
        mapping_id = await admin.mapping(agent)
        await admin.approve(mapping_id)
        rows: Rows = {("A", MONDAY): 1.0}
        await ended(gateway, agent, await ingest(gateway, agent, rows, job(mapping_id, MONDAY, MONDAY)))

        empty = await sent(gateway, agent, as_parquet({}), PARQUET)
        body = {"dataset": "demand_history", "job": job(mapping_id, MONDAY, MONDAY)}
        url = f"/agent/v1/uploads/{empty['id']}:ingest"
        batch = await ended(gateway, agent, await gateway.http.post(url, json=body, headers=gateway.as_agent(agent)))
        assert batch["status"] == "failed"
        shown = await admin.get(f"/batches/{batch['id']}")
        assert [problem["reason"] for problem in shown["problems"]] == ["empty"]
        assert await history(acme) == rows

    with_both(agent_ca, scenario)


def test_the_balance_of_a_day_that_has_begun_at_the_source_is_committed(
    migrated: str, tenants: Tenants, agent_ca: TestCA
) -> None:
    """The source's day may be ahead of UTC's: the batch is not of the future."""

    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent = await enrolled(agent_ca, acme)
        admin = Admin(api, acme)
        mapping_id = await admin.mapping(agent, STOCK)
        await admin.approve(mapping_id)
        day = datetime.now(UTC).date() + timedelta(days=1)
        table = pa.table({"item_code": ["A"], "location_code": ["1"], "snapshot_date": [day], "on_hand": [3.0]})
        buffer = io.BytesIO()
        pq.write_table(table, buffer)
        upload = await sent(gateway, agent, buffer.getvalue(), PARQUET)
        body = {"dataset": "inventory_snapshot", "job": job(mapping_id, day, day)}
        url = f"/agent/v1/uploads/{upload['id']}:ingest"
        started = await gateway.http.post(url, json=body, headers=gateway.as_agent(agent))
        assert (await ended(gateway, agent, started))["status"] == "committed"

    with_both(agent_ca, scenario)


def test_the_last_run_is_shown_and_only_of_the_agents_own_mappings(
    migrated: str, tenants: Tenants, agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        agent, other = await enrolled(agent_ca, acme), await enrolled(agent_ca, acme, "plant 2")
        admin = Admin(api, acme)
        mapping_id = await admin.mapping(agent)
        await admin.approve(mapping_id)
        at = datetime.now(UTC).replace(microsecond=0)

        async def beat(by: x509.Certificate, **report: Any) -> int:  # noqa: ANN401
            one = {"mapping_id": mapping_id, "version": 1, "code": "ok", "at": at.isoformat(), **report}
            headers = gateway.as_agent(by)
            return (await gateway.http.post("/agent/v1/heartbeat", json={"jobs": [one]}, headers=headers)).status_code

        async def shown() -> Any:  # noqa: ANN401
            return (await admin.get("/source-mappings"))["items"][0]["last_run"]

        assert await beat(other, code="stolen") == 204 and await shown() is None
        for wrong in ({"code": "ORA-01017: invalid username"}, {"database_code": "SELECT * FROM x"}, {"message": "x"}):
            assert await beat(agent, **wrong) == 422
        assert await beat(agent, read_through="2026-01-05") == 204
        run = await shown()
        assert (run["code"], run["read_through"], run["database_code"]) == ("ok", "2026-01-05", None)
        later = (at + timedelta(days=400)).isoformat()
        assert await beat(agent, code="source_can_write", database_code="1017", at=later) == 204
        run = await shown()
        assert (run["code"], run["database_code"]) == ("source_can_write", "1017")
        assert datetime.fromisoformat(run["at"]) < at + timedelta(days=1)  # not in the future

    with_both(agent_ca, scenario)


def test_the_enrolment_code_names_the_agent_and_the_plan_key(migrated: str, tenants: Tenants, agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway, api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        admin = Admin(api, acme)
        code = (await admin.ok("/agents", {"name": "plant 1"}))["enrolment_code"]
        fingerprint = (await admin.get("/agent-plan-key"))["fingerprint"]
        agent_id = (await admin.get("/agents"))["items"][0]["id"]
        assert code.split(".")[2:] == [uuid.UUID(agent_id).hex, fingerprint]
        assert (await enrol(gateway, code)).status_code == 201  # an agent of before this sends all of it
        agent = await enrolled(agent_ca, acme)
        await admin.approve(await admin.mapping(agent))
        answer = await plan_of(gateway, agent)
        assert ingestion.key_fingerprint(base64.b64decode(answer.json()["public_key"])) == fingerprint
        read_plan(answer)
        forged = {**answer.json(), "document": answer.json()["document"].replace("SD2010", "SA1010")}
        with pytest.raises(InvalidSignature):
            read_plan(httpx.Response(200, json=forged))

    with_both(agent_ca, scenario)
