"""What the identity worker does when somebody's groups changed (issue #591, ADR-0035): each case, repeats, failures and
other tenants, as `identity_rt` on a migrated throwaway database with the identity provider in memory. The real Keycloak
is in test_scim_group_access.py."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from scim_support import PATCH, SYSTEM, Company, named, with_companies
from test_ingestion import runtime

from horizon.core.db_roles import API, IDENTITY, WORKER
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import scim_group_access
from horizon.modules.tenancy.application.scim_group_access import apply_group_changes
from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable
from horizon.modules.tenancy.infrastructure import scim_groups_table, sso_table

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

PLANNER = "demand-planner"
PAIRS = (("Planners", PLANNER), ("Leads", PLANNER), ("Readers", "viewer"))


async def actions(company: Company, user_id: UUID) -> list[str]:
    return [each.action for each in await company.events("member.", user=user_id)]


def test_a_role_goes_with_its_last_group(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(*PAIRS)
        user = acme.member("ana", roles={PLANNER, "viewer"})
        ana = await acme.add("ana")
        await acme.next_day()
        groups = [await acme.add_group(name, ana) for name in ("Planners", "Leads", "Readers")]
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({PLANNER, "viewer"}, 0)

        await acme.leave(groups[0], ana)
        assert await acme.is_due()
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({PLANNER, "viewer"}, 0)  # another group of the role keeps it

        await acme.leave(groups[1], ana)
        assert user.roles == {PLANNER, "viewer"}  # the API touches nothing itself
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({"viewer"}, 1)
        assert await acme.listed(user) == ("active", {"viewer"})
        [event] = await acme.events("member.", user=user.id)
        assert (event.action, event.details["roles_before"], event.details["roles_after"]) == (
            "member.roles_changed",
            "demand-planner,viewer",
            "viewer",
        )
        assert await acme.to_look_at() == []

    with_companies(tenants, scenario)


def test_nobody_counts_on_a_role_that_a_group_took(migrated: str, tenants: list[TenantContext]) -> None:
    """The owners of S&OP stages and tasks, and who is told of purchases, are read from the tenant's list of members."""

    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Buyers", "supply-planner"), ("Leads", "approver"))
        users = [
            acme.member(name, roles={role, "viewer"}) for name, role in (("ana", "supply-planner"), ("bia", "approver"))
        ]
        people = [await acme.add(name) for name in ("ana", "bia")]
        await acme.next_day()
        groups = [await acme.add_group(name, who) for name, who in zip(("Buyers", "Leads"), people, strict=True)]
        await acme.work()

        async def able() -> tuple[list[str], frozenset[str], frozenset[str]]:
            ids = [str(user.id) for user in users]
            async with runtime(WORKER) as (worker, _w), worker.transaction(acme.context) as connection:
                buyers = await tenancy.members_who_can(connection, Permission.RECOMMENDATIONS_MANAGE, limit=10)
                approvers = await tenancy.who_can(connection, ids, Permission.STAGES_APPROVE)
                return buyers, approvers, await tenancy.who_can(connection, ids, Permission.DATA_READ)

        ana, bia = (str(user.id) for user in users)
        assert await able() == ([ana], {bia}, {ana, bia})
        for group, who in zip(groups, people, strict=True):
            await acme.leave(group, who)
        await acme.work()
        assert await able() == ([], frozenset(), {ana, bia})

    with_companies(tenants, scenario)


def test_another_group_of_the_role_keeps_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(*PAIRS)
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        planners, leads = await acme.add_group("Planners", ana), await acme.add_group("Leads")
        await acme.work()
        await acme.leave(planners, ana)
        await acme.join(leads, ana)  # moved from one to the other
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({PLANNER}, 0)

    with_companies(tenants, scenario)


def test_a_role_stays_when_a_pair_names_a_group_never_sent(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(*PAIRS)
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.work()
        await acme.leave(planners, ana)
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({PLANNER}, 1)
        [event] = await acme.events("member.", user=user.id)
        assert (event.action, event.details["reason"]) == ("member.signed_out", "group_left")

        # Sent once and deleted since, it is known to be nobody's.
        leads = await acme.add_group("Leads")
        await acme.call("DELETE", f"/Groups/{leads['id']}")
        await acme.join(planners, ana)
        await acme.leave(planners, ana)
        await acme.work()
        assert user.roles == set()

    with_companies(tenants, scenario)


def test_a_deleted_and_a_renamed_group_are_left(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER), ("Readers", "viewer"), ("entra-id", "tenant-admin"))
        ana, bia, caio = (
            acme.member(name, roles={role})
            for name, role in (("ana", PLANNER), ("bia", "viewer"), ("caio", "tenant-admin"))
        )
        people = [await acme.add(name) for name in ("ana", "bia", "caio")]
        planners = await acme.add_group("Planners", people[0])
        readers = await acme.add_group("Readers", people[1])
        admins = await acme.add_group("Admins", people[2], externalId="entra-id")
        await acme.work()

        async def rename(group: dict[str, Any], name: str) -> None:
            assert (await acme.patch_group(group, {"op": "replace", "value": {"displayName": name}})).status_code == 204
            await acme.work()

        await rename(admins, "Other")  # the pair has its id, so the name says nothing
        assert (caio.roles, caio.sessions_ended) == ({"tenant-admin"}, 0)
        await rename(planners, "Other")
        assert (ana.roles, ana.sessions_ended) == (set(), 1)
        await rename(planners, "Planners")
        assert (ana.roles, ana.sessions_ended) == (set(), 2)  # joined it again: the sign-in gives the role
        await acme.call("DELETE", f"/Groups/{readers['id']}")
        await acme.work()
        assert (bia.roles, bia.sessions_ended) == (set(), 1)

    with_companies(tenants, scenario)


def test_who_joined_is_signed_out_and_gets_no_role_here(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(*PAIRS)
        user = acme.member("ana", roles={"viewer"})
        ana = await acme.add("ana")
        await acme.add_group("Planners", ana)
        await acme.add_group("Mailing list", ana)
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({"viewer"}, 1)
        [event] = await acme.events("member.", user=user.id)
        assert (event.action, event.details["reason"]) == ("member.signed_out", "group_joined")

    with_companies(tenants, scenario)


def test_the_first_sync_signs_out_nobody_who_holds_the_role(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(*PAIRS)
        users = [acme.member(f"p{number}", roles={PLANNER}) for number in range(5)]
        people = [await acme.add(f"p{number}") for number in range(5)]
        nobody_yet = await acme.add("new")  # has no account: it is made at the first sign-in
        await acme.add_group("Planners", *people, nobody_yet)
        assert len(await acme.to_look_at()) == 6
        await acme.work()
        assert sum(user.sessions_ended for user in users) == 0 and await acme.to_look_at() == []
        assert await acme.events("member.") == []

    with_companies(tenants, scenario)


@pytest.mark.parametrize("who", ["a Horizon password", "no pairs"])
def test_whose_roles_are_not_their_groups_is_left_alone(migrated: str, tenants: list[TenantContext], who: str) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER), ("Readers", "viewer"))
        user = acme.member("ana", federated=who == "no pairs", roles={PLANNER})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.leave(planners, ana)
        await acme.add_group("Readers", ana)
        if who == "no pairs":
            await acme.pair()
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({PLANNER}, 0)
        assert await acme.to_look_at() == [] and await actions(acme, user.id) == []

    with_companies(tenants, scenario)


def test_no_request_gives_a_role(migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        async def never(*_: object) -> None:
            raise AssertionError("a role was given")

        monkeypatch.setattr(acme.keycloak, "grant_roles", never)
        every = ("tenant-admin", PLANNER, "viewer")
        await acme.pair(*((f"G-{role}", role) for role in every))
        user, out = acme.member("ana", roles=set()), acme.member("bia", roles=set())
        ana, bia = await acme.add("ana"), await acme.add("bia")
        await acme.set_active(bia, False)
        members = named(ana, bia)
        for role in every:
            made = await acme.call("POST", "/Groups", {"displayName": "other", "members": members})
            group = made.json()
            await acme.call("PUT", f"/Groups/{group['id']}", {"displayName": f"G-{role}", "members": []})
            await acme.patch_group(group, {"op": "replace", "path": "members", "value": members})
            await acme.patch_group(group, {"op": "add", "value": {"members": members, "externalId": f"G-{role}"}})
            await acme.work()
        await acme.set_active(bia, True)
        await acme.work()
        await acme.next_day()
        assert user.roles == out.roles == set() and user.sessions_ended

    with_companies(tenants, scenario)


def test_somebody_shut_out_does_not_come_back_with_the_role(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER), ("Readers", "viewer"))
        user = acme.member("ana", roles={PLANNER, "viewer"})
        ana = await acme.add("ana")
        await acme.next_day()
        planners = await acme.add_group("Planners", ana)
        await acme.add_group("Readers", ana)
        await acme.set_active(ana, False)
        await acme.work()
        await acme.leave(planners, ana)
        await acme.work()
        assert not user.enabled and user.roles == {"viewer"}
        await acme.set_active(ana, True)
        await acme.work()
        assert user.enabled and await acme.listed(user) == ("active", {"viewer"})

    with_companies(tenants, scenario)


def test_a_member_of_two_tenants_keeps_the_role(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        both = acme.member("ana", roles={PLANNER})
        both.organizations.add(f"kc-{globex.context.tenant_id}")
        theirs = globex.member("bia", roles={PLANNER})
        theirs.email = acme.address("bia")  # at an address of acme's, and not its member
        ana, bia = await acme.add("ana"), await acme.add("bia")
        planners = await acme.add_group("Planners", ana, bia)
        await acme.work()
        await acme.leave(planners, ana, bia)
        await acme.work()
        assert (both.roles, both.sessions_ended) == ({PLANNER}, 1)
        assert (theirs.roles, theirs.sessions_ended) == ({PLANNER}, 0)
        assert str(theirs.id) not in str(await acme.events())

    with_companies(tenants, scenario)


def test_work_waits_while_the_pairs_change(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.leave(planners, ana)
        await acme.pair(("Planners", PLANNER), status="running")
        await acme.work()
        assert user.roles == {PLANNER} and len(await acme.to_look_at()) == 1
        await acme.pair(("Planners", PLANNER))
        await acme.work()
        assert (user.roles, user.sessions_ended) == (set(), 1)

    with_companies(tenants, scenario)


def test_a_change_of_the_pairs_that_failed_leaves_the_old_ones_in_force(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Old", PLANNER))
        names = ("ana", "bia", "caio")
        users = [acme.member(name, roles={PLANNER}) for name in names]
        people = [await acme.add(name) for name in names]
        old, new = await acme.add_group("Old", *people), await acme.add_group("New", *people[1:])
        await acme.work()
        await acme.pair(("New", PLANNER), status="failed")
        await acme.leave(old, people[0], people[1])  # in none of the two, and in the one that was asked for
        await acme.leave(new, people[2])  # still in the one that Keycloak has
        await acme.work()
        assert [(user.roles, user.sessions_ended) for user in users] == [(set(), 1), ({PLANNER}, 1), ({PLANNER}, 1)]
        assert await acme.to_look_at() == []

    with_companies(tenants, scenario)


def test_why_somebody_was_signed_out_is_what_was_decided(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(*PAIRS)
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.add_group("Leads", ana)
        await acme.work()
        await acme.leave(planners, ana)  # keeps the role by the other group
        await acme.add_group("Readers", ana)
        await acme.work()
        [event] = await acme.events("member.", user=user.id)
        assert (event.action, event.details["reason"]) == ("member.signed_out", "group_joined")

    with_companies(tenants, scenario)


@pytest.mark.parametrize("then", ["put back", "changed again", "replaced while it was made"])
def test_after_several_changes_of_the_pairs_any_of_them_can_be_in_force(
    migrated: str, tenants: list[TenantContext], then: str
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("First", PLANNER))
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        await acme.add_group("First")
        second = await acme.add_group("Second", ana)
        # The second list may have reached Keycloak before it failed, or while the third one was asked for.
        await acme.pair(("Second", PLANNER), status="running" if then == "replaced while it was made" else "failed")
        await acme.pair(("First" if then == "put back" else "Third", PLANNER), status="failed")
        await acme.leave(second, ana)
        await acme.work()
        assert user.sessions_ended == 1
        # Known again, once a change is made.
        await acme.pair(("First", PLANNER))
        first = await acme.add_group("Third", ana)
        await acme.leave(first, ana)
        assert await acme.to_look_at() == []

    with_companies(tenants, scenario)


def test_the_pairs_that_were_made_are_never_forgotten(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Made", PLANNER))
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        made = await acme.add_group("Made", ana)
        await acme.work()
        for number in range(sso_table.MAX_EARLIER + 5):
            await acme.pair((f"Failed {number}", PLANNER), status="failed")
        async with runtime(API) as (api, _a), api.transaction(acme.context) as connection:
            assert len(await sso_table.pairs_known(connection)) <= sso_table.MAX_EARLIER + 2
        await acme.leave(made, ana)
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({PLANNER}, 1)

    with_companies(tenants, scenario)


def test_a_first_connection_that_was_not_made_takes_no_role(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER), status="failed")
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.leave(planners, ana)
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({PLANNER}, 1)

    with_companies(tenants, scenario)


def test_two_attempts_that_both_began_make_it_once(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.work()
        await acme.leave(planners, ana)
        both, make = asyncio.Barrier(2), scim_group_access._Work._make

        async def together(*given: Any) -> None:  # noqa: ANN401
            await both.wait()
            await make(*given)

        monkeypatch.setattr(scim_group_access._Work, "_make", together)
        await asyncio.wait_for(asyncio.gather(acme.work(), acme.work()), 30)
        assert user.sessions_ended == 1 and await actions(acme, user.id) == ["member.roles_changed"]

    with_companies(tenants, scenario)


def test_an_attempt_that_read_it_before_another_began_still_ends_the_sessions(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.work()
        await acme.leave(planners, ana)
        async with runtime(IDENTITY) as (work, _w), work.transaction(acme.context) as connection:
            early = await scim_groups_table.next_changes(connection, 10)
        acme.keycloak.fail.append("end_sessions")
        with pytest.raises(IdentityProviderUnavailable):
            await acme.work()
        assert (user.roles, user.sessions_ended) == (set(), 0)

        async def read_early(*_: object) -> list[scim_groups_table.GroupChange]:
            return early

        with monkeypatch.context() as patched:
            patched.setattr(scim_groups_table, "next_changes", read_early)
            async with runtime(IDENTITY) as (work, _w):
                await apply_group_changes(work, acme.context, actor=SYSTEM, directory=acme.keycloak)
        assert user.sessions_ended == 1 and await actions(acme, user.id) == ["member.roles_changed"]

    with_companies(tenants, scenario)


def test_an_earlier_address_that_is_somebody_elses_now_loses_no_work(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        other = acme.member("old", roles={PLANNER})
        theirs = await acme.add("old", active=False)
        await acme.work()  # whose account it is, is known
        await acme.call("PATCH", f"/Users/{theirs['id']}", moved(acme, "elsewhere"))
        await acme.work()
        user = acme.member("new", roles={PLANNER})
        ana = await acme.add("old", userName="ana", emails=[{"value": acme.address("old"), "type": "work"}])
        planners = await acme.add_group("Planners", ana)
        await acme.leave(planners, ana)
        await acme.call("PATCH", f"/Users/{ana['id']}", moved(acme, "new"))
        async with runtime(IDENTITY) as (work, _w):
            with pytest.raises(IdentityProviderUnavailable):
                await apply_group_changes(work, acme.context, actor=SYSTEM, directory=acme.keycloak)
        await acme.work()
        assert (user.roles, user.sessions_ended, other.roles) == (set(), 1, {PLANNER})

    with_companies(tenants, scenario)


def moved(company: Company, name: str) -> dict[str, Any]:
    """The change to another address."""
    value = company.address(name)
    operation = {"op": "replace", "path": 'emails[type eq "work"].value', "value": value}
    return {"schemas": [PATCH], "Operations": [operation]}


def test_a_new_address_whose_account_is_not_known_yet_waits(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        user = acme.member("new", roles={PLANNER})
        ana = await acme.add("old", userName="ana", emails=[{"value": acme.address("old"), "type": "work"}])
        planners = await acme.add_group("Planners", ana)
        await acme.leave(planners, ana)
        await acme.patch(ana, {"op": "replace", "path": 'emails[type eq "work"].value', "value": acme.address("new")})
        async with runtime(IDENTITY) as (work, _w):
            with pytest.raises(IdentityProviderUnavailable):  # before the people's own changes are made
                await apply_group_changes(work, acme.context, actor=SYSTEM, directory=acme.keycloak)
        assert len(await acme.to_look_at()) == 1
        await acme.work()
        assert (user.roles, user.sessions_ended) == (set(), 1)

    with_companies(tenants, scenario)


def test_groups_decide_nothing_for_who_comes_through_another_provider(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        user = acme.member("ana", roles={PLANNER}, providers={f"t-{globex.context.tenant_id}"})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.leave(planners, ana)
        await acme.work()
        assert (user.roles, user.sessions_ended) == ({PLANNER}, 0)

    with_companies(tenants, scenario)


STEPS = ["organization_of_tenant", "organizations_of", "get_account", "roles_of", "revoke_roles", "end_sessions"]


@pytest.mark.parametrize("step", STEPS)
def test_a_failure_after_each_step_is_completed(migrated: str, tenants: list[TenantContext], step: str) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        await acme.next_day()
        planners = await acme.add_group("Planners", ana)
        await acme.work()
        await acme.leave(planners, ana)
        for _ in range(3):
            acme.keycloak.fail.append(step)
            with pytest.raises(IdentityProviderUnavailable):
                await acme.work()
            assert await acme.to_look_at()
        await acme.work()
        assert (user.roles, user.sessions_ended) == (set(), 1) and await acme.to_look_at() == []
        [event] = await acme.events("member.", user=user.id)  # recorded once, with what an earlier attempt took
        assert (event.details["roles_before"], event.details["roles_after"]) == (PLANNER, "")
        assert await acme.listed(user) == ("active", set())

    with_companies(tenants, scenario)


def test_a_failed_sign_out_is_made_later(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        user = acme.member("ana", roles={PLANNER})
        ana = await acme.add("ana")
        planners = await acme.add_group("Planners", ana)
        await acme.work()
        await acme.leave(planners, ana)
        acme.keycloak.fail.append("end_sessions")
        with pytest.raises(IdentityProviderUnavailable):
            await acme.work()
        assert (user.roles, user.sessions_ended) == (set(), 0)  # the role is not put back
        [left] = await acme.to_look_at()
        assert (left["taking"], left["signing_out"]) == ([PLANNER], True)
        assert await actions(acme, user.id) == []

        ended = scim_groups_table.end_change

        async def lost(*_: object) -> None:
            raise IdentityProviderUnavailable("the commit was lost")

        monkeypatch.setattr(scim_groups_table, "end_change", lost)
        with pytest.raises(IdentityProviderUnavailable):
            await acme.work()
        monkeypatch.setattr(scim_groups_table, "end_change", ended)
        assert user.sessions_ended == 1 and await actions(acme, user.id) == []
        await acme.work()
        assert user.sessions_ended == 2 and await actions(acme, user.id) == ["member.roles_changed"]

    with_companies(tenants, scenario)


@pytest.mark.parametrize("step", ["organizations_of", "revoke_roles"])
def test_a_change_that_comes_while_one_is_made_is_not_lost(
    migrated: str, tenants: list[TenantContext], step: str
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER), ("Readers", "viewer"))
        user = acme.member("ana", roles={PLANNER, "viewer"})
        ana = await acme.add("ana")
        planners, readers = await acme.add_group("Planners", ana), await acme.add_group("Readers", ana)
        await acme.work()
        await acme.leave(planners, ana)
        reached, go_on = acme.keycloak.pause(step)
        working = asyncio.create_task(acme.work())
        await reached.wait()
        await acme.leave(readers, ana)  # no request waits for the worker
        go_on.set()
        await working
        assert user.roles == set() and await acme.to_look_at() == []
        taken = [each.details["roles_before"] for each in await acme.events("member.roles", user=user.id)]
        assert taken[0] == "demand-planner,viewer"

    with_companies(tenants, scenario)


def test_one_who_always_fails_holds_up_nobody(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scim_group_access, "BATCH", 2)

    async def scenario(acme: Company, _: Company) -> None:
        await acme.pair(("Planners", PLANNER))
        users = [acme.member(f"p{number}", roles={PLANNER}) for number in range(6)]
        people = [await acme.add(f"p{number}") for number in range(6)]
        group = await acme.add_group("Planners", *people)
        await acme.work()
        roles_of = acme.keycloak.roles_of

        async def broken(user_id: UUID) -> frozenset[str]:
            if user_id in (users[0].id, users[1].id):
                raise IdentityProviderUnavailable("this one always fails")
            return await roles_of(user_id)

        monkeypatch.setattr(acme.keycloak, "roles_of", broken)
        for each in people:  # those who fail were first
            await acme.leave(group, each)
        failures = 0
        async with runtime(IDENTITY) as (work, _):
            for _attempt in range(4):
                try:
                    await apply_group_changes(work, acme.context, actor=SYSTEM, directory=acme.keycloak)
                except IdentityProviderUnavailable:
                    failures += 1
        assert [bool(user.roles) for user in users] == [True, True, False, False, False, False]
        assert failures == 2 and len(await acme.to_look_at()) == 2

    with_companies(tenants, scenario)


def test_the_daily_run_forgets_what_nothing_needs(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        async def sent() -> frozenset[str]:
            async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
                return await scim_groups_table.sent_among(connection, {"Planners", "Readers", "Else"})

        await acme.pair(("Planners", PLANNER), ("Readers", "viewer"))
        for name in ("Planners", "Readers", "Else"):
            group = await acme.add_group(name)
            await acme.call("DELETE", f"/Groups/{group['id']}")
        assert await sent() == {"Planners", "Readers"}
        await acme.pair(("Planners", PLANNER))
        await acme.next_day()
        assert await sent() == {"Planners"}
        # Somebody was deleted at the very moment they were added to a group.
        again, ana = await acme.add_group("Planners"), await acme.add("ana")
        await acme.join(again, ana)
        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            await scim_groups_table.add_members(connection, acme.context.tenant_id, UUID(again["id"]), [uuid4()])
            people = [uuid4()]
            await scim_groups_table.put_changes(connection, acme.context.tenant_id, people, left=["viewer"], joined=[])
        assert await acme.members_of(again) == {ana["id"]}
        await acme.next_day()
        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            assert await scim_groups_table.count_members(connection) == 1
        assert [str(each["user_id"]) for each in await acme.to_look_at()] == [ana["id"]]

    with_companies(tenants, scenario)
