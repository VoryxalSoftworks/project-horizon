"""The list of members follows the identity provider, and no answer that is empty, cut short or an error removes anybody
(issue #511): on a migrated throwaway database as `identity_rt`, with the identity provider in memory. The real Keycloak
is in test_members_api.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from typing import Any
from uuid import UUID

import pytest
from members_support import InMemoryDirectory, User
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from test_member_changes import EMAIL, SYSTEM, Tenant, with_tenants

from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import member_requests as requests
from horizon.modules.tenancy.application import members_sync
from horizon.modules.tenancy.application.organizations import Account
from horizon.modules.tenancy.domain.members import ChangeStatus, Member, MemberState
from horizon.modules.tenancy.domain.sso import Provider, ProviderSettings
from horizon.modules.tenancy.infrastructure import sso_table

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ACTIVE, DISABLED, INVITED = MemberState.ACTIVE, MemberState.DISABLED, MemberState.INVITED


async def sync(tenant: Tenant, **options: bool) -> tenancy.Synced:
    return await tenancy.sync_members(tenant.work, tenant.context, actor=SYSTEM, directory=tenant.directory, **options)


async def listed(tenant: Tenant) -> dict[str, Member]:
    found, _ = await requests.list_members(tenant.api, tenant.context, PageParams(200, None))
    return {each.user_id: each for each in found}


async def events(tenant: Tenant) -> list[audit.Event]:
    async with tenant.api.transaction(tenant.context) as connection:
        rows = await connection.execute(
            text(
                "SELECT target_id, details FROM audit.events WHERE action = 'member.list_corrected'"
                " ORDER BY occurred_at, id"
            )
        )
        return list(rows)  # type: ignore[arg-type]


def join(tenant: Tenant, name: str, *roles: str, **values: object) -> User:
    return tenant.directory.user(f"{name}@example.test", tenant.context.tenant_id, roles=set(roles), **values)


async def team(tenant: Tenant, size: int) -> list[User]:
    """Members who are at the identity provider and on the list alike."""
    users = [join(tenant, f"user-{number}", "viewer") for number in range(size)]
    await sync(tenant)
    assert len(await listed(tenant)) == size
    return users


def leave(tenant: Tenant, *users: User) -> None:
    for user in users:
        user.organizations.discard(f"kc-{tenant.context.tenant_id}")


# ---- what is corrected ------------------------------------------------------------------------------------- #


def test_a_member_changed_in_the_console_is_corrected(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        ana, bia, caio = join(acme, "ana", "viewer"), join(acme, "bia", "viewer"), join(acme, "caio", "viewer")
        gone = join(acme, "gone", "viewer")
        theirs = join(globex, "theirs", "viewer")
        assert await sync(acme) == tenancy.Synced(members=4, corrections=4)
        before = await listed(acme)
        assert {each.email for each in before.values()} == {f"{n}@example.test" for n in ("ana", "bia", "caio", "gone")}

        ana.roles, bia.enabled = {"demand-planner"}, False
        leave(acme, caio)
        del acme.directory.users[gone.id]
        theirs.roles = {"tenant-admin"}
        assert await sync(acme) == tenancy.Synced(members=2, corrections=4)
        after = await listed(acme)
        assert set(after) == {str(ana.id), str(bia.id)}
        assert (after[str(ana.id)].roles, after[str(ana.id)].id) == ({"demand-planner"}, before[str(ana.id)].id)
        assert after[str(bia.id)].state is DISABLED
        assert await listed(globex) == {}  # another tenant's members are its own comparison's

        bia.enabled = True
        await sync(acme)
        assert (await listed(acme))[str(bia.id)].state is ACTIVE

    with_tenants(tenants, scenario)


def test_a_member_of_the_customers_provider_is_listed(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        user = join(acme, "federated", federated=True)  # the first sign-in gives no role
        await sync(acme)
        member = (await listed(acme))[str(user.id)]
        assert (member.state, member.roles, member.email) == (ACTIVE, frozenset(), "federated@example.test")

    with_tenants(tenants, scenario)


def test_who_came_through_the_provider_is_marked(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        theirs, ours = join(acme, "federated", "viewer", federated=True), join(acme, "local", "viewer")
        await sync(acme)
        assert not any(each.federated for each in (await listed(acme)).values())  # no connection: nobody is asked about

        async with acme.api.transaction(acme.context) as connection:
            settings = ProviderSettings(Provider.GOOGLE, client_id="app")
            assert await sso_table.put_connection(
                connection,
                acme.context.tenant_id,
                settings,
                (),
                enabled=False,
                secret_ends_on=None,
                secret=None,
                sign_out=False,
                version=1,
            )
        assert (await sync(acme)).corrections == 1
        found = await listed(acme)
        assert (found[str(theirs.id)].federated, found[str(ours.id)].federated) == (True, False)
        assert (await sync(acme)).corrections == 0

    with_tenants(tenants, scenario)


def test_the_next_seat_count_sees_the_correction(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        seats = frozenset({"demand-planner", "supply-planner"})
        user = join(acme, "planner", "demand-planner", federated=True)
        assert await tenancy.count_active_members(acme.api, acme.context, seats) == 0
        await sync(acme)
        assert await tenancy.count_active_members(acme.api, acme.context, seats) == 1
        user.roles = {"viewer"}
        await sync(acme)
        assert await tenancy.count_active_members(acme.api, acme.context, seats) == 0

    with_tenants(tenants, scenario)


def test_an_open_invitation_stays_and_one_nobody_can_accept_goes(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        join(acme, "someone", "viewer")
        await sync(acme)
        await acme.make(await acme.ask_invite("demand-planner"))
        invited = acme.directory.of(EMAIL)
        before = (await listed(acme))[str(invited.id)]
        assert await sync(acme) == tenancy.Synced(members=2)
        assert (await listed(acme))[str(invited.id)] == before and before.state is INVITED

        assert await acme.make(await acme.ask_accept(invited.id)) is ChangeStatus.DONE
        assert await sync(acme) == tenancy.Synced(members=2)

        await acme.make(await acme.ask_invite("viewer", email="late@example.test"))
        late = acme.directory.of("late@example.test")
        del acme.directory.users[late.id]
        await sync(acme)
        assert str(late.id) not in await listed(acme)

    with_tenants(tenants, scenario)


def test_a_role_given_in_the_console_ends_the_invitation(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.make(await acme.ask_invite("tenant-admin"))
        user = acme.directory.of(EMAIL)
        accepting = await acme.ask_accept(user.id)
        user.roles = {"viewer"}
        await sync(acme)
        member = (await listed(acme))[str(user.id)]
        assert (member.state, member.roles, member.expires_at) == (ACTIVE, {"viewer"}, None)
        assert await acme.make(accepting) is ChangeStatus.DONE  # it changes nothing now
        assert user.roles == {"viewer"}

    with_tenants(tenants, scenario)


def test_an_invited_user_who_is_disabled_is_disabled(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.make(await acme.ask_invite("viewer"))
        acme.directory.of(EMAIL).enabled = False
        await sync(acme)
        assert (await acme.member()).state is DISABLED

    with_tenants(tenants, scenario)


def test_an_address_that_moved_to_another_user(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        ana, bia, gone = await team(acme, 3)
        ana.email, bia.email = bia.email, ana.email
        leave(acme, gone)
        heir = join(acme, "heir", "viewer")
        heir.email, gone.email = gone.email, "elsewhere@example.test"
        await sync(acme)
        assert {each: member.email for each, member in (await listed(acme)).items()} == {
            str(user.id): user.email for user in (ana, bia, heir)
        }

    with_tenants(tenants, scenario)


def test_an_address_the_list_cannot_hold_stops_nobody(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        odd, other = join(acme, "odd", "viewer"), join(acme, "other", "viewer")
        odd.email = "no address"
        await sync(acme)
        found = await listed(acme)
        assert (found[str(odd.id)].email, found[str(other.id)].email) == (None, "other@example.test")
        assert await sync(acme) == tenancy.Synced(members=2)

    with_tenants(tenants, scenario)


def test_a_day_without_differences_writes_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        async def rows() -> list[Any]:
            async with acme.api.transaction(acme.context) as connection:
                return list(await connection.execute(text("SELECT xmin::text, m.* FROM tenancy.members m ORDER BY id")))

        await team(acme, 3)
        before, recorded = await rows(), len(await events(acme))
        assert await sync(acme) == tenancy.Synced(members=3)
        assert (await rows(), len(await events(acme))) == (before, recorded)

    with_tenants(tenants, scenario)


def test_the_last_admin_lost_in_the_console_is_reported(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        admin, other = join(acme, "admin", "tenant-admin"), join(acme, "other", "tenant-admin")
        assert not (await sync(acme)).lost_its_admins
        leave(acme, other)
        assert not (await sync(acme)).lost_its_admins
        admin.roles = {"viewer"}
        assert (await sync(acme)).lost_its_admins
        assert (await listed(acme))[str(admin.id)].roles == {"viewer"}  # the list hides nothing
        assert not (await sync(acme)).lost_its_admins  # said once

    with_tenants(tenants, scenario)


def test_events_hold_no_address(migrated: str, tenants: list[TenantContext], caplog: pytest.LogCaptureFixture) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        ana, gone = await team(acme, 2)
        ana.email, ana.roles = "ana.nova@example.test", {"approver"}
        leave(acme, gone)
        await sync(acme)
        found = [(row.target_id, row.details) for row in await events(acme)]  # type: ignore[attr-defined]
        assert sorted(each["change"] for _, each in found) == ["added", "added", "changed", "removed"]
        assert dict(found[2:])[str(ana.id)] == {
            "change": "changed",
            "roles_before": "viewer",
            "roles_after": "approver",
            "state_before": "active",
            "state_after": "active",
            "address": "changed",
            "through_provider": 0,
        }
        assert "@" not in json.dumps(found) and "example.test" not in json.dumps(found)

    with caplog.at_level(logging.DEBUG, logger="horizon"):
        with_tenants(tenants, scenario)
    assert "example.test" not in caplog.text


# ---- nobody is removed by a wrong answer, and nothing by halves ------------------------------------------- #


class Kept:
    """The list and its events as they are before a comparison that must change nothing."""

    def __init__(self, tenant: Tenant) -> None:
        self.tenant = tenant

    async def __aenter__(self) -> None:
        self.before = await listed(self.tenant), len(await events(self.tenant))

    async def __aexit__(self, *error: object) -> None:
        if error[0] is None:
            assert (await listed(self.tenant), len(await events(self.tenant))) == self.before


async def three_differences(tenant: Tenant) -> None:
    """A member to remove, one to change and one to add."""
    gone, changed = await team(tenant, 2)
    leave(tenant, gone)
    changed.roles = {"approver"}
    join(tenant, "new", "viewer")


@pytest.mark.parametrize(
    "call", ["organization_of_tenant", "count_members", "members_of", "roles_of", "organizations_of", "get_account"]
)
def test_a_failure_of_any_call_changes_nothing(migrated: str, tenants: list[TenantContext], call: str) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await three_differences(acme)
        acme.directory.fail = [call]
        async with Kept(acme):
            with pytest.raises(tenancy.IdentityProviderUnavailable):
                await sync(acme)
        assert (await sync(acme)).corrections == 3  # the next attempt

    with_tenants(tenants, scenario)


@pytest.mark.parametrize("step", ["second event", "end", "commit"])
def test_a_failure_while_writing_changes_nothing(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    record, write = members_sync.record, members_sync._write
    recorded = 0

    async def second_fails(*arguments: Any, **options: Any) -> None:  # noqa: ANN401
        nonlocal recorded
        recorded += 1
        if recorded == 2:
            raise RuntimeError("stopped")
        await record(*arguments, **options)

    async def then_stopped(*arguments: Any) -> None:  # noqa: ANN401
        await write(*arguments)
        if step == "end":
            raise RuntimeError("stopped")
        with pytest.raises(DBAPIError):  # the connection is gone when the transaction commits
            await arguments[0].execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

    async def scenario(acme: Tenant, _: Tenant) -> None:
        await three_differences(acme)
        async with Kept(acme):
            with monkeypatch.context() as patched, pytest.raises((RuntimeError, SQLAlchemyError)):
                patched.setattr(
                    members_sync, *(("record", second_fails) if step == "second event" else ("_write", then_stopped))
                )
                await sync(acme)
        assert (await sync(acme)).corrections == 3

    with_tenants(tenants, scenario)


def answering(directory: InMemoryDirectory, users: list[User], *, count: int) -> None:
    """The identity provider answers these members, and counts so many."""

    async def members_of(_organization_id: str) -> list[Account]:
        return [Account(user.id, user.email, user.enabled) for user in users]

    async def count_members(_organization_id: str) -> int:
        return count

    directory.members_of, directory.count_members = members_of, count_members  # type: ignore[method-assign]


@pytest.mark.parametrize("count", [0, 3])
def test_an_empty_answer_removes_nobody(migrated: str, tenants: list[TenantContext], count: int) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await team(acme, 3)
        answering(acme.directory, [], count=count)
        async with Kept(acme):
            if count:
                with pytest.raises(tenancy.IdentityProviderUnavailable):
                    await sync(acme)
            else:  # empty and consistent: each user is asked about, and is still a member
                await sync(acme)

    with_tenants(tenants, scenario)


def test_a_list_is_never_emptied(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        leave(acme, *await team(acme, 3))  # empty, and each user confirmed to be out
        async with Kept(acme):
            with pytest.raises(tenancy.MembersSyncRefused):
                await sync(acme)

    with_tenants(tenants, scenario)


@pytest.mark.parametrize("count", [2, 3])
def test_a_page_cut_short_removes_nobody(migrated: str, tenants: list[TenantContext], count: int) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        users = await team(acme, 3)
        answering(acme.directory, users[:2], count=count)
        async with Kept(acme):
            if count == 3:
                with pytest.raises(tenancy.IdentityProviderUnavailable):
                    await sync(acme)
            else:  # cut short, and counted so too: the missing one is asked about
                await sync(acme)

    with_tenants(tenants, scenario)


def test_a_member_who_came_while_the_pages_were_read_starts_it_again(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await team(acme, 2)
        reached, go_on = acme.directory.pause("members_of")
        syncing = asyncio.create_task(sync(acme))
        await reached.wait()
        await acme.make(await acme.ask_invite("viewer"))
        go_on.set()
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await syncing
        assert await sync(acme) == tenancy.Synced(members=3)

    with_tenants(tenants, scenario)


@pytest.mark.parametrize("how", ["removed", "disabled", "without roles"])
def test_too_many_losses_change_nothing(migrated: str, tenants: list[TenantContext], how: str) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        users = await team(acme, 20)
        users[19].roles = {"approver"}  # a good correction is not made either
        for user in users[:11]:
            if how == "removed":
                leave(acme, user)
            elif how == "disabled":
                user.enabled = False
            else:
                user.roles = set()
        async with Kept(acme):
            with pytest.raises(tenancy.MembersSyncRefused):
                await sync(acme)
            with pytest.raises(tenancy.MembersSyncRefused):  # parts are not a way past it
                await sync(acme, in_parts=True)
        assert (await sync(acme, accept_losses=True)).corrections == 12  # the operator looked

    with_tenants(tenants, scenario)


def test_losses_that_come_while_it_waits_are_counted_too(migrated: str, tenants: list[TenantContext]) -> None:
    """What the locked users are is read again, and checked again."""

    async def scenario(acme: Tenant, _: Tenant) -> None:
        users = await team(acme, 30)
        for user in users[:20]:
            user.roles = {"approver"}
        reached, go_on = acme.directory.pause("organizations_of")  # only asked once they are locked
        syncing = asyncio.create_task(sync(acme))
        await reached.wait()
        leave(acme, *users[:20])
        go_on.set()  # 7 were asked about already; the other 13 are out
        with pytest.raises(tenancy.MembersSyncRefused):
            await syncing
        assert all(each.roles == {"viewer"} for each in (await listed(acme)).values())

    with_tenants(tenants, scenario)


def test_losses_are_counted_over_all_the_parts(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        users = await team(acme, 30)
        for user in users[:20]:
            user.roles = {"approver"}
        monkeypatch.setattr(members_sync, "MAX_CORRECTIONS", 10)
        reached, go_on = acme.directory.pause("organizations_of")
        syncing = asyncio.create_task(sync(acme, in_parts=True))
        await reached.wait()
        leave(acme, *users[:20])
        go_on.set()  # 3 of the first part are out, and all 10 of the second: 13 together
        with pytest.raises(tenancy.MembersSyncRefused):
            await syncing
        assert len(await listed(acme)) == 27  # the first part was whole, the second is not made

    with_tenants(tenants, scenario)


def test_too_many_members_or_corrections_change_nothing(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        for number in range(5):
            join(acme, f"user-{number}", "viewer")
        monkeypatch.setattr(members_sync, "MAX_MEMBERS", 4)
        with pytest.raises(tenancy.MembersSyncRefused):
            await sync(acme)
        monkeypatch.setattr(members_sync, "MAX_MEMBERS", 5)
        monkeypatch.setattr(members_sync, "MAX_CORRECTIONS", 2)
        with pytest.raises(tenancy.MembersSyncRefused):
            await sync(acme)
        assert await listed(acme) == {}
        assert await sync(acme, in_parts=True) == tenancy.Synced(members=5, corrections=5)
        assert len(await listed(acme)) == 5

    with_tenants(tenants, scenario)


def test_a_change_made_meanwhile_is_kept(migrated: str, tenants: list[TenantContext]) -> None:
    """The comparison read the member before a tenant admin removed them, and holds back until that is done."""

    async def scenario(acme: Tenant, _: Tenant) -> None:
        member = await acme.joined("viewer")
        user = acme.directory.of(EMAIL)
        join(acme, "other", "viewer")
        user.roles = {"approver"}  # so there is something to correct
        reached, go_on = acme.directory.pause("remove_member")
        removing = asyncio.create_task(acme.make(await acme.ask_removal()))
        await reached.wait()  # it holds the lock on the user
        syncing = asyncio.create_task(sync(acme))
        await asyncio.sleep(0.3)
        assert not syncing.done()
        go_on.set()
        assert await removing is ChangeStatus.DONE
        await syncing
        assert member.user_id not in await listed(acme)

    with_tenants(tenants, scenario)


def test_an_organization_that_is_missing_or_closed_changes_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        tenant_id: UUID = acme.context.tenant_id
        leave(acme, (await team(acme, 2))[0])
        kept = acme.directory.organizations[tenant_id]
        async with Kept(acme):
            acme.directory.organizations[tenant_id] = tenancy.Organization(
                kept.id, kept.alias, tenant_id, enabled=False
            )
            assert await sync(acme) == tenancy.Synced(members=0, closed=True)
            del acme.directory.organizations[tenant_id]
            with pytest.raises(tenancy.TenantNotFound):
                await sync(acme)

    with_tenants(tenants, scenario)


def test_an_address_taken_while_it_reads_shows_nowhere(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        user = (await team(acme, 1))[0]
        join(acme, "heir", "viewer").email = user.email  # the identity provider moved it after it was asked
        async with Kept(acme):
            with pytest.raises(tenancy.IdentityProviderUnavailable) as raised:
                await sync(acme)
        shown = "".join(traceback.format_exception(raised.value))  # what a log and a workflow's failure show
        assert user.email not in shown and "UniqueViolation" not in shown

    with_tenants(tenants, scenario)


def test_an_erased_tenant_gets_no_member_back(migrated: str, tenants: list[TenantContext]) -> None:
    """The erasure ends between what the comparison read and what it writes."""

    async def scenario(acme: Tenant, _: Tenant) -> None:
        user = join(acme, "ana", "viewer")
        reached, go_on = acme.directory.pause("organizations_of")
        syncing = asyncio.create_task(sync(acme))
        await reached.wait()
        del acme.directory.organizations[acme.context.tenant_id], acme.directory.users[user.id]
        go_on.set()
        assert (await syncing).corrections == 0
        assert await listed(acme) == {} and await events(acme) == []

    with_tenants(tenants, scenario)
