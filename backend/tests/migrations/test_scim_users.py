"""A company's directory provisions its people over SCIM 2.0 (issue #134, ADR-0033): the real API on a migrated
throwaway database. What it does to their access is in test_scim_worker.py and test_scim_access.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from scim_support import CORE, PATCH, Company, with_companies
from sqlalchemy import text
from test_ingestion import runtime

from horizon.core.db_roles import IDENTITY
from horizon.core.http.scim import ERROR_SCHEMA, PREFIX, SCIM_JSON
from horizon.core.telemetry import _redacted
from horizon.core.tenancy import TenantContext
from horizon.modules.tenancy.application import scim_requests

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


def refused(answer: Any, status: int, scim_type: str | None = None) -> dict[str, Any]:  # noqa: ANN401
    body: dict[str, Any] = answer.json()
    assert (answer.status_code, body["status"], body.get("scimType")) == (status, str(status), scim_type), body
    assert (body["schemas"], answer.headers["content-type"]) == ([ERROR_SCHEMA], SCIM_JSON) and body["detail"]
    return body


def test_a_person_is_created_found_changed_and_deleted(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        name = {"givenName": "Ana", "familyName": "Silva"}
        ana = await acme.add("Ana.Silva", externalId="a-1", name=name, displayName="Ana Silva")
        at = f"/Users/{ana['id']}"
        assert (ana["userName"], ana["externalId"], ana["name"], ana["active"]) == (
            acme.address("Ana.Silva"),
            "a-1",
            name,
            True,
        )
        assert ana["meta"]["location"] == f"http://api{PREFIX}{at}"
        read = await acme.call("GET", at)
        assert (read.json(), read.headers["content-type"]) == (ana, SCIM_JSON)

        for wanted in (
            f'userName eq "{acme.address("ana.silva")}"',
            'externalId eq "a-1"',
            f'emails[type eq "work"].value eq "{acme.address("ana.silva")}" and active eq true',
            f'id eq "{ana["id"]}"',
        ):
            found = (await acme.call("GET", "/Users", filter=wanted)).json()
            assert (found["totalResults"], found["Resources"]) == (1, [ana]), wanted
        for wanted in ('externalId eq "A-1"', "active eq false", 'emails[type eq "home"].value eq "x"', 'id eq "x"'):
            found = (await acme.call("GET", "/Users", filter=wanted)).json()
            assert (found["totalResults"], found["Resources"]) == (0, []), wanted

        changed = await acme.patch(ana, {"op": "Replace", "path": "name.familyName", "value": "Souza"})
        assert (changed.status_code, changed.json()["name"]["familyName"]) == (200, "Souza")
        whole = {"schemas": [CORE], "userName": ana["userName"], "displayName": "Ana S."}
        replaced = (await acme.call("PUT", at, whole)).json()
        assert (replaced["displayName"], replaced["active"]) == ("Ana S.", True)
        assert not {"name", "externalId", "emails"} & replaced.keys()
        some = (await acme.call("GET", at, attributes="displayName")).json()
        assert some == {"schemas": [CORE], "id": ana["id"], "displayName": "Ana S."}

        assert (await acme.call("DELETE", at)).status_code == 204
        for method in ("GET", "DELETE"):
            refused(await acme.call(method, at), 404)
        refused(await acme.call("PUT", at, whole), 404)
        refused(await acme.patch(ana, {"op": "replace", "path": "active", "value": True}), 404)
        assert (await acme.call("GET", "/Users")).json()["totalResults"] == 0
        assert (await acme.add("Ana.Silva"))["id"] != ana["id"]  # the user name is free again
        assert [each.action for each in await acme.events("scim.")] == [
            "scim.user_created",
            "scim.user_changed",
            "scim.user_changed",
            "scim.user_deleted",
            "scim.user_created",
        ]

    with_companies(tenants, scenario)


def test_a_repeat_changes_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        ana = await acme.add("ana")
        assert not await acme.is_due()  # nobody to shut out: no work
        out = await acme.set_active(ana, False)
        assert await acme.is_due()
        await acme.work()
        [before], events = await acme.rows(), await acme.events()

        assert await acme.set_active(ana, False) == out
        assert (await acme.patch(ana, {"op": "remove", "path": "displayName"})).json() == out
        assert await acme.rows() == [before] and not before["due"]
        assert await acme.events() == events

    with_companies(tenants, scenario)


def test_two_requests_for_one_address_leave_one(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        body = {"schemas": [CORE], "userName": acme.address("ana")}
        answers = await asyncio.gather(*(acme.call("POST", "/Users", body) for _ in range(4)))
        assert sorted(each.status_code for each in answers) == [201, 409, 409, 409]
        refused(next(each for each in answers if each.status_code == 409), 409, "uniqueness")

        same = {"userName": "someone.else", "emails": [{"value": acme.address("ANA"), "type": "work"}]}
        refused(await acme.call("POST", "/Users", same), 409, "uniqueness")
        bia = await acme.add("bia")
        taken = await acme.patch(bia, {"op": "replace", "path": "userName", "value": acme.address("Ana")})
        assert acme.address("ana") not in refused(taken, 409, "uniqueness")["detail"].lower()
        assert len(await acme.events("scim.")) == 2

    with_companies(tenants, scenario)


def test_pages_and_their_limits(migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        added = [(await acme.add(f"p{number}"))["id"] for number in range(5)]
        await globex.add("theirs")

        async def page(**params: str) -> tuple[list[str], int, int, int]:
            body = (await acme.call("GET", "/Users", **params)).json()
            ids = [each["id"] for each in body["Resources"]]
            return ids, body["totalResults"], body["startIndex"], body["itemsPerPage"]

        assert await page() == (added, 5, 1, 5)
        assert await page(startIndex="1", count="2") == (added[:2], 5, 1, 2)
        assert await page(startIndex="5", count="2") == (added[4:], 5, 5, 1)
        assert await page(startIndex="0", count="1") == (added[:1], 5, 1, 1)
        assert await page(startIndex="999999999") == ([], 5, 999999999, 0)
        assert await page(count="0") == await page(count="-3") == ([], 5, 1, 0)
        assert len((await page(count="999999"))[0]) == 5
        for params in ({"count": "many"}, {"startIndex": "1.5"}, {"count": "9" * 30}):
            refused(await acme.call("GET", "/Users", **params), 400, "invalidValue")

        monkeypatch.setattr(scim_requests, "MAX_PEOPLE", 5)
        one_more = {"schemas": [CORE], "userName": acme.address("p6")}
        refused(await acme.call("POST", "/Users", one_more), 400, "tooMany")
        assert (await globex.add("p6"))["active"]  # the limit is each tenant's

    with_companies(tenants, scenario)


def test_what_is_not_supported_says_so(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        for method, path in (*(("GET", "/Me"), ("POST", "/Bulk"), ("POST", "/.search"), ("POST", "/Users/.search")),):
            refused(await acme.call(method, path, {} if method == "POST" else None), 501)
        refused(await acme.call("GET", "/Nothing"), 404)
        refused(await acme.call("DELETE", "/Users"), 405)
        for wanted in ('userName sw "a"', 'title eq "x"', 'userName eq "a" or userName eq "b"', "userName eq true"):
            refused(await acme.call("GET", "/Users", filter=wanted), 400, "invalidFilter")
        refused(await acme.call("GET", "/Users", filter='userName eq "\\u0000"'), 400, "invalidFilter")
        for body in ([], "x", None):
            refused(await acme.call("POST", "/Users", body), 400, "invalidSyntax")
        await acme.add("ana")
        both = {"attributes": "id", "excludedAttributes": "name"}
        refused(await acme.call("GET", "/Users", **both), 400, "invalidValue")
        refused(await acme.call("POST", "/Users", {"userName": acme.address("bia")}, **both), 400, "invalidValue")
        assert (await acme.call("GET", "/Users")).json()["totalResults"] == 1  # refused before it was made

        config = (await acme.call("GET", "/ServiceProviderConfig")).json()
        supported = {name for name, each in config.items() if isinstance(each, dict) and each.get("supported")}
        assert supported == {"patch", "filter"}
        kinds = (await acme.call("GET", "/ResourceTypes")).json()["Resources"]
        schemas = (await acme.call("GET", "/Schemas")).json()["Resources"]
        assert [each["id"] for each in kinds] == ["User", "Group"]
        for kind, schema in zip(kinds, schemas, strict=True):
            assert kind == (await acme.call("GET", f"/ResourceTypes/{kind['id']}")).json()
            assert schema == (await acme.call("GET", f"/Schemas/{kind['schema']}")).json()

    with_companies(tenants, scenario)


def test_a_body_that_is_too_large_is_refused_in_scims_shape(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        for size in (64, 1024):  # the route's own limit, and the API's
            refused(await acme.call("POST", "/Users", {"userName": "a" * 1024 * size}), 413)
        nested = await acme.http.post(
            f"{PREFIX}/Users", content="[" * 60_000, headers={"Authorization": f"Bearer {acme.key}"}
        )
        refused(nested, 400, "invalidSyntax")

    with_companies(tenants, scenario)


def test_an_address_outside_the_proven_domains_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    """With the same words whether the address has an account, here or in another tenant, or none."""

    async def scenario(acme: Company, globex: Company) -> None:
        globex.member("known")
        said = set()
        for address in (
            *(globex.address("known"), globex.address("unknown"), "a@example.org", f"a@sub.{acme.domain}"),
            f"a@{acme.domain}.example.org",
        ):
            for body in ({"userName": address}, {"userName": "ana", "emails": [{"value": address}]}):
                said.add(refused(await acme.call("POST", "/Users", body), 400, "invalidValue")["detail"])
        assert len(said) == 1

        ana = await acme.add("ana")
        moved = await acme.patch(ana, {"op": "replace", "path": "userName", "value": globex.address("known")})
        assert refused(moved, 400, "invalidValue")["detail"] in said
        leaves = {"userName": globex.address("known"), "active": False}
        assert (await acme.call("PUT", f"/Users/{ana['id']}", leaves)).json()["active"] is False  # nobody stays for it
        assert await globex.events() == []

    with_companies(tenants, scenario)


def test_a_password_is_never_kept(
    migrated: str, tenants: list[TenantContext], caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        ana = await acme.add("ana", password="synthetic-password")  # noqa: S106
        changed = await acme.patch(ana, {"op": "replace", "path": "password", "value": "synthetic-password"})
        assert "synthetic-password" not in str([ana, changed.json(), await acme.rows(), await acme.events()])

    with caplog.at_level(logging.DEBUG):
        with_companies(tenants, scenario)
    assert "synthetic-password" not in caplog.text


def test_no_address_in_an_event_a_log_or_a_trace(
    migrated: str, tenants: list[TenantContext], caplog: pytest.LogCaptureFixture, spans: InMemorySpanExporter
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        person = {"externalId": "secret-id", "name": {"givenName": "Secreta", "familyName": "Silva"}}
        ana = await acme.add("secreta", **person)
        acme.member("secreta")
        await acme.call("GET", "/Users", filter=f'userName eq "{acme.address("secreta")}"')
        await acme.call("GET", "/Users", filter=f'userName co "{acme.address("secreta")}"')
        await acme.call("POST", "/Users", {"userName": acme.address("secreta")})
        await acme.set_active(ana, False)
        await acme.work()
        await acme.call("DELETE", f"/Users/{ana['id']}")
        await acme.work()
        found = await acme.events()
        assert {each.action for each in found} > {"scim.user_created", "member.deactivated", "scim.user_deleted"}
        assert not any(word in str(found).lower() for word in ("secret", "silva", acme.domain))

    with caplog.at_level(logging.INFO):
        with_companies(tenants, scenario)
    told = caplog.text + str([record.__dict__ for record in caplog.records if record.name.startswith("horizon")])
    assert "secreta" not in told.lower() and "secret-id" not in told
    exported = [_redacted(span).to_json() for span in spans.get_finished_spans()]  # as they leave the process
    assert exported and "secreta" not in str(exported).lower()


def test_a_patch_is_made_whole_or_not_at_all(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        ana = await acme.add("ana")
        out = {"op": "replace", "path": "active", "value": False}
        refused(await acme.patch(ana, out, {"op": "replace", "path": "nothing", "value": 1}), 400, "invalidPath")
        assert await acme.reads_active(ana) and not await acme.is_due()
        without_schema = await acme.call("PATCH", f"/Users/{ana['id']}", {"schemas": [CORE], "Operations": [out]})
        assert PATCH in refused(without_schema, 400, "invalidSyntax")["detail"]

    with_companies(tenants, scenario)


def test_a_person_whose_change_is_being_made_is_asked_for_later(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scim_requests, "LOCK_WAIT", "100ms")

    async def scenario(acme: Company, _: Company) -> None:
        ana = await acme.add("ana")
        async with runtime(IDENTITY) as (work, _work), work.transaction(acme.context) as connection:
            await connection.execute(text("SELECT id FROM tenancy.scim_users FOR UPDATE"))
            busy = await acme.patch(ana, {"op": "replace", "path": "active", "value": False})
        refused(busy, 503)
        assert int(busy.headers["retry-after"]) > 0
        assert not (await acme.set_active(ana, False))["active"]

    with_companies(tenants, scenario)
