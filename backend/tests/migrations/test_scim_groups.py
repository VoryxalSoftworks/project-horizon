"""The groups that a tenant's directory sends over SCIM (issue #591, ADR-0035): the requests, on a migrated throwaway
database. What they do to somebody's role is in test_scim_group_worker.py and test_scim_group_access.py."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import uuid4

import pytest
from scim_support import PATCH, Company, named, with_companies

from horizon.core.http.scim import MAX_GROUP_BODY
from horizon.core.tenancy import TenantContext
from horizon.modules.tenancy.application import scim_group_requests as service

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


async def found(company: Company, wanted: str, **params: str) -> list[dict[str, Any]]:
    answer = await company.call("GET", "/Groups", filter=wanted, **params)
    assert answer.status_code == 200, answer.text
    resources: list[dict[str, Any]] = answer.json()["Resources"]
    return resources


def test_a_group_is_created_found_renamed_and_deleted(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        ana = await acme.add("ana")
        made = await acme.call(
            "POST", "/Groups", {"displayName": "Planners", "externalId": "g-1", "members": named(ana)}
        )
        group = made.json()
        assert made.status_code == 201 and made.headers["location"] == group["meta"]["location"]
        assert group["members"] == [{"value": ana["id"], "type": "User"}]
        assert (await acme.call("GET", f"/Groups/{group['id']}")).json() == group
        short = (await acme.call("GET", f"/Groups/{group['id']}", excludedAttributes="members")).json()
        assert "members" not in short and short["displayName"] == "Planners"

        for wanted in (
            'displayName eq "planners"',
            'externalId eq "g-1"',
            f'id eq "{group["id"]}" and members eq "{ana["id"]}"',
        ):
            [each] = await found(acme, wanted)
            assert each["id"] == group["id"] and "members" not in each
        [each] = await found(acme, 'externalId eq "g-1"', attributes="members,displayName")
        assert each["members"] == group["members"] and "externalId" not in each
        for nobody in ('displayName eq "Other"', f'members eq "{uuid4()}"', 'id eq "x"'):
            assert await found(acme, nobody) == []
        assert (await acme.call("GET", "/Groups", filter='owner eq "x"')).json()["scimType"] == "invalidFilter"

        renamed = await acme.patch_group(group, {"op": "Replace", "path": "displayName", "value": "Demand"})
        assert (renamed.status_code, renamed.content) == (204, b"")
        shown = await acme.call(
            "PATCH",
            f"/Groups/{group['id']}",
            {"schemas": [PATCH], "Operations": [{"op": "replace", "value": {"displayName": "S&OP"}}]},
            attributes="displayName",
        )
        assert (shown.status_code, shown.json()["displayName"]) == (200, "S&OP") and "members" not in shown.json()

        assert (await acme.call("DELETE", f"/Groups/{group['id']}")).status_code == 204
        for method in ("GET", "DELETE"):
            assert (await acme.call(method, f"/Groups/{group['id']}")).status_code == 404
        assert [each.action for each in await acme.events("scim.group")] == [
            "scim.group_created",
            "scim.group_changed",
            "scim.group_changed",
            "scim.group_deleted",
        ]

    with_companies(tenants, scenario)


def test_members_are_added_removed_and_replaced(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        ana, bia, caio = [await acme.add(name) for name in ("ana", "bia", "caio")]
        group = await acme.add_group("Planners")
        assert group["members"] == []
        await acme.join(group, ana, bia)
        await acme.leave(group, ana)
        assert await acme.members_of(group) == {bia["id"]}
        await acme.patch_group(
            group,
            {"op": "remove", "path": f'members[value eq "{bia["id"]}"]'},
            {"op": "add", "path": "members", "value": named(ana, caio)},
        )
        assert await acme.members_of(group) == {ana["id"], caio["id"]}
        put = await acme.call("PUT", f"/Groups/{group['id']}", {"displayName": "Planners", "members": named(bia)})
        assert put.status_code == 200 and put.json()["members"] == [{"value": bia["id"], "type": "User"}]
        await acme.call("PUT", f"/Groups/{group['id']}", {"displayName": "Demand"})
        assert await acme.members_of(group) == {bia["id"]}  # what is left out stays
        await acme.call("DELETE", f"/Users/{bia['id']}")
        assert await acme.members_of(group) == set()
        assert await acme.to_look_at() == [] and len(await acme.rows()) == 3  # no pair names it: no work

    with_companies(tenants, scenario)


def test_a_repeat_changes_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", "viewer"))
        ana = await acme.add("ana")
        group = await acme.add_group("Planners", ana)
        acme.member("ana")
        await acme.work()
        before = (await acme.call("GET", f"/Groups/{group['id']}")).json()
        events = len(await acme.events("scim."))
        await acme.join(group, ana)
        await acme.patch_group(group, {"op": "replace", "value": {"id": group["id"], "displayName": "Planners"}})
        await acme.patch_group(group, {"op": "replace", "path": "members", "value": named(ana)})
        await acme.patch_group(group, {"op": "remove", "path": f'members[value eq "{uuid4()}"]'})
        assert (await acme.call("GET", f"/Groups/{group['id']}")).json() == before
        assert len(await acme.events("scim.")) == events and await acme.to_look_at() == []
        again = await acme.call("POST", "/Groups", {"displayName": "Planners"})
        assert (again.status_code, again.json()["scimType"]) == (409, "uniqueness")

    with_companies(tenants, scenario)


def test_names_are_unique_only_without_an_id_of_the_directory(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        await acme.add_group("Planners", externalId="g-1")
        await acme.add_group("Planners", externalId="g-2")
        await acme.add_group("Planners")
        await globex.add_group("Planners", externalId="g-1")
        taken = await acme.call("POST", "/Groups", {"displayName": "Other", "externalId": "g-1"})
        assert taken.status_code == 409
        assert len(await found(acme, 'displayName eq "Planners"')) == 3

    with_companies(tenants, scenario)


def test_a_request_is_made_whole_or_not_at_all(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        ana, bia = await acme.add("ana"), await acme.add("bia")
        group = await acme.add_group("Planners", ana)
        refused = await acme.patch_group(
            group,
            {"op": "replace", "path": "displayName", "value": "Other"},
            {"op": "remove", "path": "members"},
            {"op": "add", "path": "members", "value": [*named(bia), {"value": str(uuid4())}]},
        )
        assert refused.status_code == 400 and "number 2" in refused.json()["detail"]
        assert await acme.members_of(group) == {ana["id"]}
        assert (await acme.call("GET", f"/Groups/{group['id']}")).json()["displayName"] == "Planners"

    with_companies(tenants, scenario)


def test_an_unknown_member_is_refused_and_a_group_as_member_is_not_followed(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        ana, theirs = await acme.add("ana"), await globex.add("bia")
        inner = await acme.add_group("Inner")
        for unknown in ({"value": str(uuid4())}, *named(theirs)):  # another tenant's reads as nobody
            refused = await acme.call("POST", "/Groups", {"displayName": "P", "members": [unknown]})
            assert (refused.status_code, refused.json()["scimType"]) == (400, "invalidValue")
        nested = [{"value": inner["id"]}, {"value": str(uuid4()), "type": "Group"}]
        made = await acme.call("POST", "/Groups", {"displayName": "P", "members": [*nested, *named(ana)]})
        assert made.status_code == 201 and made.json()["members"] == [{"value": ana["id"], "type": "User"}]
        last = (await acme.events("scim.group_created"))[-1]
        assert last.details["groups_not_followed"] == 2 and last.details["members_added"] == 1

    with_companies(tenants, scenario)


def test_two_requests_at_once_keep_both_changes(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("One", "viewer"), ("Two", "demand-planner"))
        people = [await acme.add(f"p{number}") for number in range(6)]
        one, two = await acme.add_group("One", *people[:3]), await acme.add_group("Two", *people[:3])
        await asyncio.gather(
            acme.join(one, *people[3:]),
            acme.leave(one, *people[:2]),
            acme.join(two, *reversed(people[3:])),
            acme.leave(two, *reversed(people[:2])),
        )
        expected = {each["id"] for each in people[2:]}
        assert await acme.members_of(one) == await acme.members_of(two) == expected
        work = {str(each["user_id"]): each for each in await acme.to_look_at()}
        assert set(work[people[0]["id"]]["left_roles"]) == {"viewer", "demand-planner"}

    with_companies(tenants, scenario)


def test_the_limits(migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "MAX_GROUPS", 2)
    monkeypatch.setattr(service, "MAX_MEMBERS", 2)
    monkeypatch.setattr(service, "MAX_MEMBERSHIPS", 3)

    async def scenario(acme: Company, _: Company) -> None:
        ana, bia, caio = [await acme.add(name) for name in ("ana", "bia", "caio")]
        one, two = await acme.add_group("One", ana, bia), await acme.add_group("Two")

        async def refused(group: dict[str, Any], *members: dict[str, Any]) -> None:
            answer = await acme.patch_group(group, {"op": "add", "path": "members", "value": named(*members)})
            assert (answer.status_code, answer.json()["scimType"]) == (400, "tooMany")

        await refused(one, caio)
        await refused(two, ana, bia, caio)
        await refused(two, ana, bia)
        await acme.join(two, ana)
        third = await acme.call("POST", "/Groups", {"displayName": "Three"})
        assert (third.status_code, third.json()["scimType"]) == (400, "tooMany")
        many = await acme.call("GET", "/Groups", attributes="members")
        assert (many.status_code, many.json()["scimType"]) == (400, "tooMany")
        listed = (await acme.call("GET", "/Groups", count="1", startIndex="2")).json()
        assert (listed["totalResults"], [each["id"] for each in listed["Resources"]]) == (2, [two["id"]])

        large = {"displayName": "x", "ignored": "y" * MAX_GROUP_BODY}
        assert (await acme.call("PUT", f"/Groups/{one['id']}", large)).status_code == 413
        fits = {"displayName": "One", "ignored": "y" * (MAX_GROUP_BODY - 100)}
        assert (await acme.call("PUT", f"/Groups/{one['id']}", fits)).status_code == 200

    with_companies(tenants, scenario)


def test_another_tenants_group_and_person_are_not_found(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        ana = await acme.add("ana")
        group = await acme.add_group("Planners", ana, externalId="g-1")
        path = f"/Groups/{group['id']}"
        assert (await globex.call("GET", path)).status_code == 404
        assert (await globex.call("DELETE", path)).status_code == 404
        assert (await globex.patch_group(group, {"op": "remove", "path": "members"})).status_code == 404
        assert (await globex.call("PUT", path, {"displayName": "x"})).status_code == 404
        for wanted in ('externalId eq "g-1"', f'members eq "{ana["id"]}"', f'id eq "{group["id"]}"'):
            assert await found(globex, wanted) == []
        assert await acme.members_of(group) == {ana["id"]}

    with_companies(tenants, scenario)


def test_no_name_in_an_event_a_log_or_a_trace(
    migrated: str, tenants: list[TenantContext], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="horizon")

    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("secret-name", "viewer"))
        ana = await acme.add("ana")
        group = await acme.add_group("secret-name", ana, externalId="secret-id")
        await found(acme, 'displayName eq "secret-name"')
        await acme.call("POST", "/Groups", {"displayName": "secret-name", "externalId": "secret-id"})
        await acme.patch_group(group, {"op": "replace", "path": "displayName", "value": "secret-other"})
        await acme.call("DELETE", f"/Groups/{group['id']}")
        assert "secret-" not in str(await acme.events("scim.", "member."))

    with_companies(tenants, scenario)
    assert "secret-" not in caplog.text
