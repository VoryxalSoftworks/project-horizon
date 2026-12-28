"""What the identity worker does to the access of the people a directory provisions (issue #134, ADR-0033): refusals,
repeats, failures and other tenants, as `identity_rt` on a migrated throwaway database with the identity provider in
memory. The real Keycloak is in test_scim_access.py, the last tenant admin in test_last_tenant_admin.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import pytest
from scim_support import SYSTEM, Company, with_companies
from sqlalchemy import text
from test_ingestion import runtime

from horizon.core.db_roles import API, IDENTITY
from horizon.core.tenancy import TenantContext
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import scim_access
from horizon.modules.tenancy.application.scim_access import apply_changes
from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable
from horizon.modules.tenancy.domain.scim import SCIM_ITEM
from horizon.modules.tenancy.workflows import scim_apply_starter

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


async def deactivate(company: Company, user_id: UUID) -> None:
    """The operator's `deactivate-user`."""
    async with runtime(IDENTITY) as (work, _):
        await tenancy.deactivate_user(
            work, user_id=user_id, actor=SYSTEM, directory=company.keycloak, contexts=TenantContext
        )


@pytest.mark.parametrize("federated", [True, False])
def test_somebody_goes_and_comes_back(migrated: str, tenants: list[TenantContext], federated: bool) -> None:  # noqa: FBT001
    async def scenario(acme: Company, _: Company) -> None:
        user = acme.member("ana", federated=federated, roles={"demand-planner"})
        await acme.next_day()
        ana = await acme.add("Ana")

        assert not (await acme.set_active(ana, False))["active"]
        assert user.enabled  # the API touches nothing itself
        await acme.work()
        assert (user.enabled, user.sessions_ended, user.roles) == (False, 1, {"demand-planner"})
        assert await acme.listed(user) == ("disabled", {"demand-planner"})

        assert (await acme.set_active(ana, True))["active"]
        await acme.work()
        assert user.enabled and await acme.listed(user) == ("active", {"demand-planner"})
        assert [each.action for each in await acme.events("member.", user=user.id)] == [
            "member.deactivated",
            "member.reactivated",
        ]

    with_companies(tenants, scenario)


def test_somebody_deleted_is_out_forgotten_and_can_be_added_again(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        user = acme.member("ana")
        ana = await acme.add("ana", displayName="Ana")
        await acme.call("DELETE", f"/Users/{ana['id']}")
        await acme.work()
        assert not user.enabled
        [row] = await acme.rows()
        assert (row["account_id"], row["shut_out"], row["due"]) == (str(user.id), True, False)
        assert not any(row[name] for name in ("user_name", "address", "email", "display_name", "external_id"))

        await acme.add("ana")
        await acme.work()
        [row] = await acme.rows()
        assert user.enabled and (row["account_id"], row["shut_out"]) == (str(user.id), False)

        never = await acme.add("never-signed-in")
        await acme.call("DELETE", f"/Users/{never['id']}")
        await acme.work()
        assert len(await acme.rows()) == 1  # nothing to remember of somebody without an account

    with_companies(tenants, scenario)


def test_deleted_and_added_again_before_the_worker_ran(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        user = acme.member("ana")
        ana = await acme.add("ana")
        await acme.call("DELETE", f"/Users/{ana['id']}")
        again = await acme.add("ana")
        await acme.work()
        assert user.enabled
        await acme.set_active(again, False)
        await acme.work()
        assert not user.enabled and len(await acme.rows()) == 1

    with_companies(tenants, scenario)


def test_scim_never_lets_in_whom_somebody_else_shut_out(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        before, after = acme.member("before"), acme.member("after")
        people = [await acme.add("before"), await acme.add("after")]
        await deactivate(acme, before.id)
        for person in people:
            await acme.set_active(person, False)
        await acme.work()
        await deactivate(acme, after.id)  # an account taken over, say: SCIM had shut it out first
        for person in people:
            await acme.set_active(person, True)
        await acme.work()
        assert not before.enabled and not after.enabled
        assert await acme.events("member.reactivated") == []

        await acme.call("DELETE", f"/Users/{people[0]['id']}")
        await acme.work()
        await acme.add("before")
        await acme.work()
        assert not before.enabled  # nor by the way of a new user

    with_companies(tenants, scenario)


def test_a_deactivation_wins_over_a_return_at_the_same_moment(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        user = acme.member("ana")
        ana = await acme.add("ana")
        await acme.set_active(ana, False)
        await acme.work()
        await acme.set_active(ana, True)
        inside, go_on = asyncio.Event(), asyncio.Event()
        enable = acme.keycloak.enable_user

        async def slow(user_id: UUID) -> None:
            inside.set()
            await go_on.wait()
            await enable(user_id)

        acme.keycloak.enable_user = slow  # type: ignore[method-assign]
        back = asyncio.create_task(acme.work())
        await inside.wait()
        out = asyncio.create_task(deactivate(acme, user.id))
        await asyncio.sleep(0.3)  # it waits for the row
        go_on.set()
        await asyncio.gather(back, out)
        assert not user.enabled

    with_companies(tenants, scenario)


def test_an_account_of_another_tenant_is_untouched_and_not_told(migrated: str, tenants: list[TenantContext]) -> None:
    """An address of the company whose account is another tenant's member, a consultant say."""

    async def scenario(acme: Company, globex: Company) -> None:
        theirs = acme.keycloak.user(acme.address("consultant"), globex.context.tenant_id, roles={"viewer"})
        nobody = acme.keycloak.user(acme.address("nowhere"))
        for name in ("consultant", "nowhere", "without-account"):
            person = await acme.add(name)
            assert set(person) == {"schemas", "id", "userName", "active", "meta"}
            assert not (await acme.set_active(person, False))["active"]
        await acme.work()
        await acme.next_day()
        assert theirs.enabled and nobody.enabled and theirs.sessions_ended == 0
        assert {(row["account_id"], row["shut_out"], row["refused"], row["due"]) for row in await acme.rows()} == {
            (None, False, None, False)
        }
        assert await acme.events("member.") == await globex.events() == []

    with_companies(tenants, scenario)


def test_a_member_of_two_tenants_stays_in_the_other(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        both = acme.keycloak.user(
            acme.address("both"), acme.context.tenant_id, globex.context.tenant_id, roles={"viewer"}
        )
        person = await acme.add("both")
        await acme.set_active(person, False)
        await acme.work()
        assert both.enabled and both.organizations == {f"kc-{globex.context.tenant_id}"}
        assert [each.action for each in await acme.events("member.")] == ["member.removed"]
        await acme.set_active(person, True)
        await acme.work()
        assert both.organizations == {f"kc-{globex.context.tenant_id}"}  # back is an invitation
        assert await globex.events("member.") == []

    with_companies(tenants, scenario)


def test_a_domain_that_was_given_up_reaches_nobody(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        user = acme.member("ana", federated=False)
        ana = await acme.add("ana")
        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            await connection.execute(text("UPDATE tenancy.sso_domains SET state = 'removing'"))
        await acme.set_active(ana, False)
        await acme.work()
        assert user.enabled
        back = await acme.patch(ana, {"op": "replace", "path": "active", "value": True})
        assert back.status_code == 400

    with_companies(tenants, scenario)


def test_an_account_made_after_the_deactivation_is_caught_daily(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        for company in (acme, globex):
            await company.set_active(await company.add("late"), False)
            await company.work()
        late, theirs = acme.member("late"), globex.member("late")
        assert await acme.next_day() == 1
        assert (late.enabled, theirs.enabled) == (False, True)
        assert await acme.next_day() == 0
        late.enabled = True  # by hand, in the console
        assert await acme.next_day() == 1 and not late.enabled

    with_companies(tenants, scenario)


def test_an_address_that_goes_to_somebody_else_shuts_out_the_right_one(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        ana_account = acme.member("silva")
        ana = await acme.add("silva")
        moved = await acme.patch(ana, {"op": "replace", "path": "userName", "value": acme.address("souza")})
        assert moved.status_code == 200
        bia = await acme.add("silva")  # she gets the address that Ana had, and no account yet
        await acme.set_active(bia, False)
        acme.keycloak.fail.append("find_account")
        with pytest.raises(IdentityProviderUnavailable):
            await acme.work()
        assert ana_account.enabled
        await acme.work()
        assert ana_account.enabled
        await acme.set_active(ana, False)
        await acme.work()
        assert not ana_account.enabled

    with_companies(tenants, scenario)


def test_the_user_name_finds_an_account_that_the_mail_address_does_not(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        user = acme.member("ana")
        ana = await acme.add("ana", emails=[{"value": acme.address("ana.silva"), "type": "work"}])
        await acme.set_active(ana, False)
        await acme.work()
        assert not user.enabled

    with_companies(tenants, scenario)


@pytest.mark.parametrize("step", ["find_account", "organizations_of", "disable_user", "end_sessions"])
def test_a_failure_after_each_step_is_completed(migrated: str, tenants: list[TenantContext], step: str) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        user, other = acme.member("ana"), acme.member("bia")
        ana, bia = await acme.add("ana"), await acme.add("bia")
        await acme.set_active(ana, False)
        await acme.set_active(bia, False)
        acme.keycloak.fail.append(step)
        with pytest.raises(IdentityProviderUnavailable):
            await acme.work()
        assert user.enabled is not other.enabled or step in ("end_sessions",)  # one failed, and the other went on
        await acme.work()
        assert not user.enabled and not other.enabled and min(user.sessions_ended, other.sessions_ended) >= 1
        for each in (user, other):  # recorded once
            assert [event.action for event in await acme.events("member.", user=each.id)] == ["member.deactivated"]

        await acme.set_active(ana, True)
        acme.keycloak.fail.append("enable_user")
        with pytest.raises(IdentityProviderUnavailable):
            await acme.work()
        assert not user.enabled
        await acme.work()
        assert user.enabled
        assert len(await acme.events("member.reactivated")) == 1

    with_companies(tenants, scenario)


def test_a_change_that_comes_while_one_is_made_is_not_lost(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        user = acme.member("ana")
        ana = await acme.add("ana")
        await acme.set_active(ana, False)
        reached, go_on = acme.keycloak.pause("organizations_of")
        working = asyncio.create_task(acme.work())
        await reached.wait()
        await acme.set_active(ana, True)
        go_on.set()
        await working
        assert user.enabled and await acme.reads_active(ana)
        [row] = await acme.rows()
        assert (row["due"], row["shut_out"]) == (False, False)

    with_companies(tenants, scenario)


def test_many_people_are_made_in_batches(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scim_access, "BATCH", 3)

    async def scenario(acme: Company, _: Company) -> None:
        users = [acme.member(f"p{number}") for number in range(7)]
        for number in range(7):
            await acme.add(f"p{number}", active=False)
        async with runtime(IDENTITY) as (work, _):
            more = [await apply_changes(work, acme.context, actor=SYSTEM, directory=acme.keycloak) for _ in range(3)]
        assert more == [True, True, False] and not any(user.enabled for user in users)

    with_companies(tenants, scenario)


def test_an_invitation_that_was_open_can_be_sent_again(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        user = acme.member("ana", federated=False, roles=set(), password=False)
        async with runtime(IDENTITY) as (work, _), work.transaction(acme.context) as connection:
            await connection.execute(
                text(
                    "INSERT INTO tenancy.members (tenant_id, id, user_id, email, roles, state, expires_at) VALUES "
                    "(:tenant, gen_random_uuid(), :user, :email, '{viewer}', 'invited', now() + interval '1 day')"
                ),
                {"tenant": acme.context.tenant_id, "user": str(user.id), "email": user.email},
            )
        ana = await acme.add("ana", active=False)
        await acme.work()
        assert not user.enabled and await acme.listed(user) == ("disabled", {"viewer"})
        await acme.set_active(ana, True)
        await acme.work()
        assert user.enabled and await acme.listed(user) == ("invited", {"viewer"})

    with_companies(tenants, scenario)


def test_the_scheduler_starts_the_worker_while_something_is_left(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    async def start(*_: object, kind: str, key: str, **__: object) -> None:
        started.append(f"{kind}:{key}")

    async def running(*_: object) -> bool:
        return False

    monkeypatch.setattr(scim_apply_starter, "start_tenant_workflow", start)
    monkeypatch.setattr(scim_apply_starter, "is_running", running)

    async def scenario(acme: Company, globex: Company) -> None:
        now = datetime.now(UTC)

        async def look(company: Company, item: str = SCIM_ITEM) -> datetime | None:
            async with runtime(API) as (api, _):
                nothing: object = None
                return await scim_apply_starter.start_due_scim(
                    nothing, nothing, nothing, api, company.context, item, now
                )  # type: ignore[arg-type]

        acme.member("ana")
        await acme.set_active(await acme.add("ana"), False)
        assert await acme.is_due() and not await globex.is_due()
        assert await look(acme) == now + scim_apply_starter.LOOK
        assert (await look(globex), await look(acme, "other"), started) == (None, None, ["scim-apply:people"])
        await acme.work()
        assert await look(acme) is None and len(started) == 1

    with_companies(tenants, scenario)
