"""The requests that Entra ID and Okta document, in their order and shape (issues #134 and #591). Their sources:

- Entra ID: https://learn.microsoft.com/entra/identity/app-provisioning/use-scim-to-provision-users-and-groups and
  .../application-provisioning-config-problem-scim-compatibility (`aadOptscim062020`);
- Okta: https://developer.okta.com/docs/api/openapi/okta-scim/guides/scim-20/ and its published test suite
  (Okta-SCIM-20-SPEC-Test.json).

They prove that Horizon answers what is documented, and not what a real directory sends with a customer's settings, how
it retries, or its TLS: a person tries that (docs/04-operations/customer-provisioning.md)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from scim_support import CORE, PATCH, Company, with_companies

from horizon.core.http.scim import ERROR_SCHEMA
from horizon.core.tenancy import TenantContext
from horizon.modules.tenancy.domain.scim import LIST
from horizon.modules.tenancy.domain.scim_filter import GROUP

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ENTERPRISE = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
WORK = 'emails[type eq "work"].value'


@pytest.mark.parametrize("compliant", [False, True], ids=["default", "aadOptscim062020"])
def test_the_requests_of_entra_id(migrated: str, tenants: list[TenantContext], compliant: bool) -> None:  # noqa: FBT001
    async def scenario(acme: Company, _: Company) -> None:
        # "Test connection": somebody who does not exist.
        nobody = await acme.call("GET", "/Users", filter=f'userName eq "{uuid4()}"')
        assert (nobody.status_code, nobody.json()["totalResults"], nobody.json()["Resources"]) == (200, 0, [])
        assert nobody.json()["schemas"] == [LIST]

        upn = acme.address("ana")
        body = {
            "schemas": [CORE, ENTERPRISE],
            "externalId": "0a21f0f2-8d2a-4f8e-bf98-7363c4aed4ef",
            "userName": upn,
            "active": True,
            "addresses": None,
            "displayName": None,
            "emails": [{"type": "work", "value": upn, "primary": True}],
            "meta": {"resourceType": "User"},
            "name": {"familyName": "Silva", "givenName": "Ana"},
            "phoneNumbers": None,
            "preferredLanguage": None,
            "title": None,
            ENTERPRISE: {"department": None, "manager": None},
        }
        made = await acme.call("POST", "/Users", body)
        assert made.status_code == 201 and made.headers["location"] == made.json()["meta"]["location"]
        ana = made.json()
        assert (ana["externalId"], ana["active"], ana["name"]) == (body["externalId"], True, body["name"])
        assert (await acme.call("POST", "/Users", body)).status_code == 409
        found = (await acme.call("GET", "/Users", filter=f'externalId eq "{body["externalId"]}"')).json()
        assert [each["id"] for each in found["Resources"]] == [ana["id"]]

        manager = {"op": "Add", "path": "manager", "value": [{"$ref": "http://x/scim/Users/1", "value": "1"}]}
        assert (await acme.patch(ana, manager)).json().get("scimType") == "invalidPath"  # without its schema's name
        if compliant:
            updates: list[dict[str, Any]] = [
                {"op": "replace", "path": WORK, "value": acme.address("ana.souza")},
                {
                    "op": "replace",
                    "value": {
                        "displayName": "Ana Souza",
                        "name.familyName": "Souza",
                        f"{ENTERPRISE}:department": "S&OP",
                    },
                },
            ]
            out: dict[str, Any] = {"op": "replace", "path": "active", "value": False}
        else:
            updates = [
                {"op": "Replace", "path": WORK, "value": acme.address("ana.souza")},
                {"op": "Add", "path": "displayName", "value": "Ana Souza"},
                {"op": "Replace", "path": "name.familyName", "value": "Souza"},
                {"op": "Add", "path": f"{ENTERPRISE}:department", "value": "S&OP"},
                {"op": "Add", "path": 'addresses[type eq "work"].postalCode', "value": "01000-000"},
            ]
            out = {"op": "Replace", "path": "active", "value": "False"}
        changed = await acme.patch(ana, *updates)
        assert changed.status_code == 200, changed.text
        assert (changed.json()["displayName"], changed.json()["name"]["familyName"]) == ("Ana Souza", "Souza")
        assert changed.json()["emails"][0]["value"] == acme.address("ana.souza")

        user = acme.member("ana")
        assert (await acme.patch(ana, out)).json()["active"] is False  # disabled, unassigned or soft-deleted
        await acme.work()
        assert not user.enabled
        assert (await acme.call("GET", f"/Users/{ana['id']}")).status_code == 200  # inactive people are still found
        assert (await acme.call("DELETE", f"/Users/{ana['id']}")).status_code == 204  # 30 days later
        assert (await acme.call("GET", f"/Users/{ana['id']}")).status_code == 404

    with_companies(tenants, scenario)


@pytest.mark.parametrize("compliant", [False, True], ids=["default", "aadOptscim062020"])
def test_the_group_requests_of_entra_id(migrated: str, tenants: list[TenantContext], compliant: bool) -> None:  # noqa: FBT001
    async def scenario(acme: Company, _: Company) -> None:
        object_id = "8aa1a0c0-c4c3-4bc0-b4a5-2ef676900159"
        await acme.pair((object_id, "demand-planner"))
        account = acme.member("ana", roles={"demand-planner"})
        ana = await acme.add("ana")
        search = {"excludedAttributes": "members", "filter": 'displayName eq "Planners"'}
        assert (await acme.call("GET", "/Groups", **search)).json()["totalResults"] == 0
        body = {
            "schemas": [GROUP, "http://schemas.microsoft.com/2006/11/ResourceManagement/ADSCIM/2.0/Group"],
            "externalId": object_id,
            "displayName": "Planners",
            "meta": {"resourceType": "Group"},
        }
        made = await acme.call("POST", "/Groups", body)
        assert (made.status_code, made.json()["members"], made.json()["externalId"]) == (201, [], object_id)
        group = made.json()
        path = f"/Groups/{group['id']}"
        assert [each["id"] for each in (await acme.call("GET", "/Groups", **search)).json()["Resources"]] == [
            group["id"]
        ]
        read = await acme.call("GET", path, excludedAttributes="members")
        assert read.status_code == 200 and "members" not in read.json()

        rename = {"op": "Replace", "path": "displayName", "value": "Demand planners"}
        add = {"op": "Add", "path": "members", "value": [{"$ref": None, "value": ana["id"]}]}
        remove: dict[str, Any] = {"op": "Remove", "path": "members", "value": [{"$ref": None, "value": ana["id"]}]}
        if compliant:
            rename, add = {**rename, "op": "replace"}, {**add, "op": "add"}
            remove = {"op": "remove", "path": f'members[value eq "{ana["id"]}"]'}
        for operation in (rename, add):
            answer = await acme.patch_group(group, operation)
            assert (answer.status_code, answer.content) == (204, b"")
        await acme.work()
        assert (account.roles, account.sessions_ended) == ({"demand-planner"}, 0)
        assert (await acme.patch_group(group, remove)).status_code == 204
        await acme.work()
        assert (account.roles, account.sessions_ended) == (set(), 1)
        assert (await acme.call("DELETE", path)).status_code == 204

    with_companies(tenants, scenario)


@pytest.mark.parametrize("wizard", [False, True], ids=["PATCH", "PUT"])
def test_the_group_requests_of_okta(migrated: str, tenants: list[TenantContext], wizard: bool) -> None:  # noqa: FBT001
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Test SCIMv2", "viewer"))
        accounts = [acme.member(name, roles={"viewer"}) for name in ("ana", "bia")]
        ana, bia = [{"value": (await acme.add(name))["id"], "display": acme.address(name)} for name in ("ana", "bia")]
        empty = (await acme.call("GET", "/Groups", startIndex="1", count="100")).json()
        assert (empty["totalResults"], empty["startIndex"], empty["itemsPerPage"], empty["Resources"]) == (0, 1, 0, [])
        made = await acme.call("POST", "/Groups", {"schemas": [GROUP], "displayName": "Test SCIMv2", "members": []})
        assert made.status_code == 201 and made.json()["meta"]["resourceType"] == "Group"
        group = made.json()
        path = f"/Groups/{group['id']}"
        named_so = {"filter": 'displayName eq "Test SCIMv2"', "startIndex": "1", "count": "100"}
        assert (await acme.call("GET", "/Groups", **named_so)).json()["totalResults"] == 1

        async def members(*who: dict[str, Any], name: str = "Test SCIMv2") -> None:
            """The whole group (custom applications), or its members and name (the catalogue's)."""
            if wizard:
                whole = {"schemas": [GROUP], "id": group["id"], "displayName": name, "members": list(who)}
                answer = await acme.call("PUT", path, whole)
                assert answer.status_code == 200 and answer.json()["displayName"] == name
            else:
                answer = await acme.patch_group(
                    group,
                    {"op": "replace", "path": "members", "value": list(who)},
                    {"op": "replace", "value": {"id": group["id"], "displayName": name}},
                )
                assert answer.status_code == 204
            await acme.work()

        await members(ana, bia)
        read = (await acme.call("GET", path)).json()["members"]
        assert {each["value"] for each in read} == {ana["value"], bia["value"]}
        if not wizard:
            both = await acme.patch_group(
                group,
                {"op": "remove", "path": f'members[value eq "{ana["value"]}"]'},
                {"op": "add", "path": "members", "value": [bia]},
            )
            assert both.status_code == 204
            await acme.work()
        await members(bia)
        assert [(each.roles, each.sessions_ended) for each in accounts] == [(set(), 1), ({"viewer"}, 0)]
        await members(bia, name="Test SCIMv20")  # the sign-in sends the new name, which no pair has
        assert (accounts[1].roles, accounts[1].sessions_ended) == (set(), 1)
        assert (await acme.call("DELETE", path)).status_code == 204

    with_companies(tenants, scenario)


def test_the_requests_of_okta(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        assert (await acme.call("GET", "/Users", startIndex="1", count="2")).status_code == 200
        email = acme.address("test.user")
        asked = {"filter": f'userName eq "{email}"', "startIndex": "1", "count": "100"}
        assert (await acme.call("GET", "/Users", **asked)).json()["Resources"] == []
        body = {
            "schemas": [CORE],
            "userName": email,
            "name": {"givenName": "Test", "familyName": "User"},
            "emails": [{"primary": True, "value": email, "type": "work"}],
            "displayName": "Test User",
            "locale": "en-US",
            "externalId": "00ujl29u0le5T6Aj10h7",
            "groups": [],
            "password": "1mz050nq",
            "active": True,
        }
        made = await acme.call("POST", "/Users", body)
        assert made.status_code == 201 and "password" not in made.json()
        user, account = made.json(), acme.member("test.user")
        path = f"/Users/{user['id']}"
        # An integration made with the wizard replaces the whole user, also to shut somebody out.
        whole = (await acme.call("GET", path)).json()
        renamed = await acme.call("PUT", path, {**whole, "displayName": "Another", "groups": []})
        assert (renamed.status_code, renamed.json()["displayName"]) == (200, "Another")
        assert (await acme.call("PUT", path, {**whole, "active": False})).json()["active"] is False
        await acme.work()
        assert not account.enabled
        assert (await acme.call("PUT", path, {**whole, "active": True})).json()["active"] is True
        await acme.work()
        assert account.enabled
        # One of its catalogue sends this.
        out = {"schemas": [PATCH], "Operations": [{"op": "replace", "value": {"active": False}}]}
        assert (await acme.call("PATCH", path, out)).json()["active"] is False
        await acme.work()
        assert not account.enabled

    with_companies(tenants, scenario)


def test_the_checks_of_oktas_published_suite(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        name = {"givenName": "Runscope123", "familyName": "Okta"}
        first = await acme.add("first", name=name, emails=[{"value": acme.address("first"), "type": "work"}])
        page = (await acme.call("GET", "/Users", count="1", startIndex="1")).json()
        assert LIST in page["schemas"]
        assert all(type(page[each]) is int for each in ("itemsPerPage", "startIndex", "totalResults"))
        [shown] = page["Resources"]
        assert shown["id"] and shown["userName"] and shown["active"] and shown["emails"][0]["value"]
        assert shown["name"]["familyName"] and shown["name"]["givenName"]
        assert (await acme.call("GET", f"/Users/{first['id']}")).json()["id"] == first["id"]
        invalid = await acme.call("GET", "/Users", filter='userName eq "abc123@nobody.example"')
        assert (invalid.status_code, invalid.json()["totalResults"]) == (200, 0)
        for unknown in ("010101001010101011001010101011", "00919288221112222"):
            missing = await acme.call("GET", f"/Users/{unknown}")
            assert (missing.status_code, missing.json()["status"]) == (404, "404")
            assert missing.json()["detail"] and missing.json()["schemas"] == [ERROR_SCHEMA]

        email = acme.address("runscope123")
        person = {
            "schemas": [CORE],
            "userName": email,
            "name": name,
            "emails": [{"primary": True, "value": email, "type": "work"}],
            "displayName": "Runscope123 Okta",
            "active": True,
        }
        made = await acme.call("POST", "/Users", person)
        assert (made.status_code, made.json()["active"], made.json()["userName"]) == (201, True, email)
        read = (await acme.call("GET", f"/Users/{made.json()['id']}")).json()
        assert (read["name"], read["userName"]) == (name, email)
        assert (await acme.call("POST", "/Users", person)).status_code == 409
        capitals = await acme.call("GET", "/Users", filter=f'userName eq "{email.upper()}"')
        assert (capitals.status_code, capitals.json()["totalResults"]) == (200, 1)
        acme.key = "non-token"
        refused = await acme.call("GET", "/Users", filter=f'userName eq "{email}"')
        assert (refused.status_code, refused.json()["status"]) == (401, "401")
        assert refused.json()["schemas"] == [ERROR_SCHEMA]

    with_companies(tenants, scenario)
