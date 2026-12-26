"""Bridge Agent enrolment and certificate rotation (issue #34, ADR-0022), on a migrated throwaway database: a tenant
admin creates an agent through the API, the agent spends its one-time code at the real gateway for its first
certificate, and rotates it. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from agent_certs import TestCA, fingerprint, leaf, signing_request
from cryptography import x509
from pydantic import SecretStr
from sqlalchemy import text
from test_ingestion import new_tenant, runtime
from test_ingestion_gateway import Gateway, with_gateway
from test_upload_routes import VIEWER, Api, with_api

from horizon.core.db_roles import ADMIN, API, INGEST
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.ingestion import api as ingestion

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ADMIN_ROLE = ("tenant-admin",)
TENANT_ADMIN = audit.Actor.user("admin-1")


@pytest.fixture(scope="module")
def agent_ca() -> TestCA:
    return TestCA.new()


def signing(ca: TestCA, scenario: Any) -> Any:  # noqa: ANN401
    return with_gateway(ca, scenario, gateway_agent_ca_key=SecretStr(ca.key_pem))


async def created(context: TenantContext, name: str = "plant 1") -> ingestion.NewAgent:
    """An agent a tenant admin created, as the API's role does it."""
    async with runtime(API) as (work, _):
        return await ingestion.create_agent(work, context, name=name, actor=TENANT_ADMIN)


async def enrol(gateway: Gateway, code: str, csr: str | None = None) -> httpx.Response:
    csr = csr or signing_request()[1]
    return await gateway.http.post("/agent/v1/enrol", json={"code": code, "csr": csr})


async def enrolled(gateway: Gateway, context: TenantContext) -> tuple[ingestion.NewAgent, x509.Certificate]:
    new = await created(context)
    answer = await enrol(gateway, str(new.code))
    assert answer.status_code == 201, answer.text
    return new, leaf(answer.json()["certificate"])


async def heartbeat(gateway: Gateway, certificate: x509.Certificate) -> int:
    answer = await gateway.http.post("/agent/v1/heartbeat", json={}, headers=gateway.as_agent(certificate))
    return answer.status_code


async def rotated(gateway: Gateway, certificate: x509.Certificate) -> x509.Certificate:
    answer = await gateway.http.post(
        "/agent/v1/certificate", json={"csr": signing_request()[1]}, headers=gateway.as_agent(certificate)
    )
    assert answer.status_code == 201, answer.text
    return leaf(answer.json()["certificate"])


async def record(context: TenantContext, agent_id: uuid.UUID) -> dict[str, Any]:
    async with runtime(INGEST) as (work, _), work.transaction(context) as conn:
        found = await conn.execute(text("SELECT * FROM ingestion.agents WHERE id = :id"), {"id": agent_id})
        return dict(found.mappings().one())


async def actions(context: TenantContext, agent_id: uuid.UUID) -> list[str]:
    async with runtime(ADMIN) as (work, _), work.engine.connect() as conn:
        found = await conn.execute(
            text("SELECT action FROM audit.events WHERE tenant_id = :t AND target_id = :a ORDER BY occurred_at, id"),
            {"t": context.tenant_id, "a": str(agent_id)},
        )
        return list(found.scalars())


def test_a_code_enrols_its_agent_once(migrated: str, tenants: list[TenantContext], agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme = await new_tenant(tenants, "acme")
        new = await created(acme)
        stored = await record(acme, new.agent.id)
        assert stored["status"] == "pending" and stored["enrolment_code_sha256"] == new.code.secret_sha256
        assert new.code.secret not in str(stored)  # only the code's hash is kept

        key, csr = signing_request()
        answer = await enrol(gateway, str(new.code), csr)

        assert answer.status_code == 201, answer.text
        certificate = leaf(answer.json()["certificate"])
        assert certificate.public_key() == key.public_key()
        assert await heartbeat(gateway, certificate) == 204  # the gateway accepts it
        stored = await record(acme, new.agent.id)
        assert (stored["status"], stored["certificate_sha256"]) == ("active", fingerprint(certificate))
        assert stored["enrolment_code_sha256"] is None and stored["certificate_expires_at"] is not None
        again = await enrol(gateway, str(new.code))
        assert (again.status_code, again.json()["code"]) == (401, "agent_refused")
        assert await actions(acme, new.agent.id) == ["agent.created", "agent.enrolled"]

    signing(agent_ca, scenario)


def test_wrong_expired_revoked_and_other_tenants_codes_are_refused_alike(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        expired, revoked, kept = await created(acme), await created(acme), await created(acme)
        async with runtime(ADMIN) as (work, _), work.engine.begin() as conn:
            await conn.execute(
                text("UPDATE ingestion.agents SET enrolment_expires_at = now() - interval '1 second' WHERE id = :id"),
                {"id": expired.agent.id},
            )
        async with runtime(API) as (work, _):
            await ingestion.revoke_agent(work, acme, revoked.agent.id, actor=TENANT_ADMIN)
        codes = [
            str(expired.code),
            str(revoked.code),
            f"{other.tenant_id}.{kept.code.secret}",  # the right secret, another tenant
            f"{acme.tenant_id}.{'a' * 32}",  # a wrong secret
            f"{uuid.uuid4()}.{kept.code.secret}",  # no such tenant
            "not-a-code",
        ]
        for code in codes:
            answer = await enrol(gateway, code)
            assert (answer.status_code, answer.json()["code"]) == (401, "agent_refused"), code
        assert (await record(acme, kept.agent.id))["status"] == "pending"
        bad_csr = await enrol(gateway, str(kept.code), "-----BEGIN CERTIFICATE REQUEST-----\nAA==")
        assert (bad_csr.status_code, bad_csr.json()["code"]) == (422, "invalid_csr")
        assert (await enrol(gateway, str(kept.code))).status_code == 201  # a refused try spent nothing

    signing(agent_ca, scenario)


def test_a_rotated_certificate_takes_over_on_its_first_use(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme = await new_tenant(tenants, "acme")
        new, first = await enrolled(gateway, acme)

        lost = await rotated(gateway, first)  # an answer the agent never got
        second = await rotated(gateway, first)
        assert await heartbeat(gateway, first) == 204  # the old one works until the new one is used
        assert await heartbeat(gateway, lost) == 401  # replaced by the later rotation
        assert await heartbeat(gateway, second) == 204
        assert await heartbeat(gateway, first) == 401  # from the switch on, the old one acts for nobody
        stored = await record(acme, new.agent.id)
        assert (stored["certificate_sha256"], stored["next_certificate_sha256"]) == (fingerprint(second), None)
        assert await actions(acme, new.agent.id) == [
            "agent.created",
            "agent.enrolled",
            "agent.certificate_signed",
            "agent.certificate_signed",
            "agent.certificate_rotated",
        ]

    signing(agent_ca, scenario)


def test_first_uses_of_a_rotated_certificate_at_once_all_work(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme = await new_tenant(tenants, "acme")
        new, first = await enrolled(gateway, acme)
        second = await rotated(gateway, first)

        assert await asyncio.gather(*(heartbeat(gateway, second) for _ in range(4))) == [204] * 4

        assert (await actions(acme, new.agent.id)).count("agent.certificate_rotated") == 1

    signing(agent_ca, scenario)


def test_a_revoked_agent_cannot_rotate(migrated: str, tenants: list[TenantContext], agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme = await new_tenant(tenants, "acme")
        new, certificate = await enrolled(gateway, acme)
        async with runtime(API) as (work, _):
            await ingestion.revoke_agent(work, acme, new.agent.id, actor=TENANT_ADMIN)
        answer = await gateway.http.post(
            "/agent/v1/certificate", json={"csr": signing_request()[1]}, headers=gateway.as_agent(certificate)
        )
        assert (answer.status_code, answer.json()["code"]) == (401, "agent_refused")

    signing(agent_ca, scenario)


def test_without_the_ca_key_the_gateway_enrols_nothing(
    migrated: str, tenants: list[TenantContext], agent_ca: TestCA
) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme = await new_tenant(tenants, "acme")
        new = await created(acme)
        answer = await enrol(gateway, str(new.code))
        assert (answer.status_code, answer.json()["code"]) == (401, "agent_refused")
        assert (await record(acme, new.agent.id))["status"] == "pending"

    with_gateway(agent_ca, scenario)


def test_enrolment_is_rate_limited_per_address(migrated: str, tenants: list[TenantContext], agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway) -> None:
        statuses = [(await enrol(gateway, "not-a-code")).status_code for _ in range(3)]
        assert statuses == [401, 401, 429]

    with_gateway(agent_ca, scenario, gateway_agent_ca_key=SecretStr(agent_ca.key_pem), gateway_enrolments_per_minute=2)


def test_only_a_tenant_admin_creates_an_agent_and_sees_its_code_once(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        viewer = await api.http.post("/v1/agents", json={"name": "plant 1"}, headers=api.caller(acme, VIEWER))
        planner = await api.http.post(
            "/v1/agents", json={"name": "plant 1"}, headers=api.caller(acme, ("planning-admin",))
        )
        made = await api.http.post("/v1/agents", json={"name": "plant 1"}, headers=api.caller(acme, ADMIN_ROLE))

        assert (viewer.status_code, planner.status_code) == (403, 403)
        assert made.status_code == 201, made.text
        assert made.headers["cache-control"] == "no-store"
        body = made.json()
        code = ingestion.EnrolmentCode.parse(body["enrolment_code"])
        assert (code.tenant_id, body["status"], body["name"]) == (acme.tenant_id, "pending", "plant 1")
        stored = await record(acme, uuid.UUID(body["agent_id"]))
        assert stored["enrolment_code_sha256"] == code.secret_sha256

    with_api(scenario)


def test_the_api_role_only_creates_pending_agents(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        new = await created(acme)
        async with runtime(API) as (work, _):
            for statement in (
                "SELECT * FROM ingestion.agents",
                "UPDATE ingestion.agents SET status = 'active'",
                "DELETE FROM ingestion.agents",
            ):
                with pytest.raises(Exception, match="permission denied"):
                    async with work.transaction(acme) as conn:
                        await conn.execute(text(statement))
        assert (await record(acme, new.agent.id))["status"] == "pending"

    with_api(scenario)


def test_another_tenant_sees_none_of_an_agent(migrated: str, tenants: list[TenantContext], agent_ca: TestCA) -> None:
    async def scenario(gateway: Gateway) -> None:
        acme, other = await new_tenant(tenants, "acme"), await new_tenant(tenants, "other")
        new, _ = await enrolled(gateway, acme)
        async with runtime(INGEST) as (work, _), work.transaction(other) as conn:
            found = await conn.execute(
                text("SELECT count(*) FROM ingestion.agents WHERE id = :id"), {"id": new.agent.id}
            )
            assert found.scalar_one() == 0

    signing(agent_ca, scenario)
