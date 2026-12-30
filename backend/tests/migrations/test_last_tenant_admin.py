"""A tenant keeps at least one tenant admin (issue #260), whoever changes its members and however many at once, on a
migrated throwaway database as `identity_rt`, with the identity provider in memory. The real Keycloak is in
test_member_roles.py and test_access_revocation.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any
from uuid import UUID

import pytest
from members_support import InMemoryDirectory, User
from scim_support import prove
from sqlalchemy import text
from test_member_changes import ADMIN, ANY, SYSTEM, Tenant, with_tenants

from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import member_requests as requests
from horizon.modules.tenancy.application import scim_group_requests, scim_requests, tenant_admins
from horizon.modules.tenancy.application.scim_access import apply_changes, look_again
from horizon.modules.tenancy.application.scim_group_access import apply_group_changes
from horizon.modules.tenancy.domain.members import ChangeStatus, MemberState
from horizon.modules.tenancy.domain.scim import Person, ScimUser
from horizon.modules.tenancy.domain.scim_groups import created

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Act = Callable[[], Awaitable[object]]


async def people(tenant: Tenant, *names: str, role: str = "tenant-admin") -> list[User]:
    """Members of the tenant who hold `role`, listed in the table too."""
    users = [
        tenant.directory.user(f"{name}@example.test", tenant.context.tenant_id, roles={role, "viewer"})
        for name in names
    ]
    await tenancy.sync_members(tenant.work, tenant.context, actor=SYSTEM, directory=tenant.directory)
    return users


async def ask(tenant: Tenant, what: str, user: User) -> Act:
    """The change, asked for by a tenant admin, ready to be made by the identity worker: its status."""
    listed, _ = await requests.list_members(tenant.api, tenant.context, PageParams(50, None))
    member = next(each for each in listed if each.user_id == str(user.id))
    if what == "demote":
        change = await requests.request_roles(
            tenant.api, tenant._start, tenant.context, member.id, frozenset({"viewer"}), expected=ANY, actor=ADMIN
        )
    else:
        change = await requests.request_removal(tenant.api, tenant._start, tenant.context, member.id, actor=ADMIN)

    async def make() -> object:
        await tenant.make(change.id)
        return (await tenant.outcome(change.id))[1]

    return make


def operate(tenant: Tenant, what: str, user: User) -> Act:
    """The same change by the operator's command: the code of its refusal, None when it was made."""

    async def make() -> object:
        common: dict[str, Any] = {"user_id": user.id, "actor": SYSTEM, "directory": tenant.directory}
        try:
            if what == "demote":
                await tenancy.set_member_roles(tenant.work, tenant.context, roles=frozenset({"viewer"}), **common)
            else:
                await tenancy.remove_member(tenant.work, tenant.context, **common)
        except tenancy.TenancyError as error:
            return error.code
        return None

    return make


def admins(tenant: Tenant) -> list[User]:
    organization = f"kc-{tenant.context.tenant_id}"
    users = tenant.directory.users.values()
    return [
        each for each in users if organization in each.organizations and each.enabled and "tenant-admin" in each.roles
    ]


async def actions(tenant: Tenant, user: User) -> list[str]:
    """What the log has on the user, but for the comparison that listed them (`people`)."""
    found, _ = await audit.list_events(tenant.api, tenant.context, audit.EventFilter(), PageParams(100, None))
    recorded = [each.action for each in found if each.target_id == str(user.id)]
    return [action for action in recorded if action != "member.list_corrected"]


def let_them_meet(directory: InMemoryDirectory, users: list[User]) -> None:
    """Hold each change just before it is made until the changes to all of `users` are there, for a second at most.
    Decided without a lock on the tenant's admins, all of them get there; with it, the others are still waiting."""
    missing, all_here = {user.id for user in users}, asyncio.Event()
    revoke, remove = directory.revoke_roles, directory.remove_member

    async def meet(user_id: UUID) -> None:
        missing.discard(user_id)
        if not missing:
            all_here.set()
        with suppress(TimeoutError):
            async with asyncio.timeout(1):
                await all_here.wait()

    async def revoke_roles(user_id: UUID, roles: frozenset[str]) -> None:
        await meet(user_id)
        await revoke(user_id, roles)

    async def remove_member(organization_id: str, user_id: UUID) -> bool:
        await meet(user_id)
        return await remove(organization_id, user_id)

    directory.revoke_roles = revoke_roles  # type: ignore[method-assign]
    directory.remove_member = remove_member  # type: ignore[method-assign]


@pytest.mark.parametrize("path", ["asked", "operator"])
@pytest.mark.parametrize("what", ["demote", "remove"])
def test_the_last_tenant_admin_stays_and_nothing_is_recorded(
    migrated: str, tenants: list[TenantContext], what: str, path: str
) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        [last] = await people(acme, "last")
        await people(acme, "viewer", role="viewer")
        await people(globex, "theirs")  # another tenant's admin does not count
        act = await ask(acme, what, last) if path == "asked" else operate(acme, what, last)

        assert await act() == "last_tenant_admin"

        assert admins(acme) == [last] and last.roles == {"tenant-admin", "viewer"} and last.sessions_ended == 0
        listed, _ = await requests.list_members(acme.api, acme.context, PageParams(10, None))
        assert {each.user_id: each.roles for each in listed}[str(last.id)] == last.roles
        assert await actions(acme, last) == []

        await people(acme, "next")
        assert await (await ask(acme, what, last) if path == "asked" else operate(acme, what, last))() is None

    with_tenants(tenants, scenario)


@pytest.mark.parametrize("path", ["asked", "operator"])
@pytest.mark.parametrize("both", [("demote", "demote"), ("remove", "remove"), ("demote", "remove")])
def test_two_admins_demoting_or_removing_each_other_leave_one(
    migrated: str, tenants: list[TenantContext], both: tuple[str, str], path: str
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        users = await people(acme, "ana", "bruno")
        acts = [
            await ask(acme, what, user) if path == "asked" else operate(acme, what, user)
            for what, user in zip(both, users, strict=True)
        ]
        let_them_meet(acme.directory, users)

        outcomes = await asyncio.gather(*(act() for act in acts))

        assert sorted(outcomes, key=str) == [None, "last_tenant_admin"]
        [left] = admins(acme)
        assert left is users[outcomes.index("last_tenant_admin")]
        assert await actions(acme, left) == []

    with_tenants(tenants, scenario)


def test_only_an_enabled_member_who_holds_the_role_saves_the_last_one(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        last, disabled, demoted, gone = await people(acme, "last", "disabled", "demoted", "gone")
        await acme.make(await acme.ask_invite("tenant-admin", email="invited@example.test"))
        # The identity provider changed, and the list still has all three as active admins.
        disabled.enabled = False
        demoted.roles = {"viewer"}
        gone.organizations = {f"kc-{globex.context.tenant_id}"}
        assert await operate(acme, "demote", last)() == "last_tenant_admin"

        acme.directory.user("unlisted@example.test", acme.context.tenant_id, roles={"tenant-admin"})
        assert await operate(acme, "demote", last)() is None

    with_tenants(tenants, scenario)


def test_an_admin_of_the_provider_does_not_count(migrated: str, tenants: list[TenantContext]) -> None:
    """Somebody who comes through the tenant's own identity provider (issue #37): it can stop working any day."""

    async def scenario(acme: Tenant, _: Tenant) -> None:
        ana, bruno = await people(acme, "ana", "bruno")
        bruno.federated = True
        assert await (await ask(acme, "demote", ana))() == "last_tenant_admin"
        assert await (await ask(acme, "demote", bruno))() is None  # they are no admin to keep
        assert (ana.roles, bruno.roles) == ({"tenant-admin", "viewer"}, {"viewer"})

    with_tenants(tenants, scenario)


def test_a_disabled_admin_is_no_admin_to_keep(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        [last] = await people(acme, "last")
        assert await operate(acme, "remove", last)() == "last_tenant_admin"
        ended = await deactivate(acme, last)
        assert ended == tenancy.Deactivation([acme.context.tenant_id], [acme.context.tenant_id], [])
        assert await operate(acme, "remove", last)() is None

    with_tenants(tenants, scenario)


async def deactivate(tenant: Tenant, user: User) -> tenancy.Deactivation:
    return await tenancy.deactivate_user(
        tenant.work, user_id=user.id, actor=SYSTEM, directory=tenant.directory, contexts=TenantContext
    )


def test_a_deactivation_during_a_demotion_names_the_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    """The demotion counted on the admin who is deactivated before it ends: the deactivation waits, then says so."""

    async def scenario(acme: Tenant, _: Tenant) -> None:
        ana, bruno = await people(acme, "ana", "bruno")
        reached, go_on = asyncio.Event(), asyncio.Event()
        revoke = acme.directory.revoke_roles

        async def held(user_id: UUID, roles: frozenset[str]) -> None:
            reached.set()
            await go_on.wait()
            await revoke(user_id, roles)

        acme.directory.revoke_roles = held  # type: ignore[method-assign]
        demoting = asyncio.create_task(operate(acme, "demote", ana)())
        await reached.wait()
        deactivating = asyncio.create_task(deactivate(acme, bruno))
        await asyncio.sleep(0.5)
        assert not bruno.enabled and not deactivating.done()
        go_on.set()

        assert await demoting is None
        assert (await deactivating).without_admin == [acme.context.tenant_id]

    with_tenants(tenants, scenario)


def test_a_deactivation_that_cannot_check_is_done_and_says_so(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        [last] = await people(acme, "last")

        async def down(_organization_id: str) -> list[Any]:
            raise tenancy.IdentityProviderUnavailable("down")

        monkeypatch.setattr(acme.directory, "members_of", down)
        ended = await deactivate(acme, last)
        assert ended == tenancy.Deactivation([acme.context.tenant_id], [], unchecked=[acme.context.tenant_id])
        assert not last.enabled and await actions(acme, last) == ["user.deactivated"]

    with_tenants(tenants, scenario)


def test_a_slow_identity_provider_changes_nothing(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        [last] = await people(acme, "last")
        monkeypatch.setattr(tenant_admins, "CHECK_SECONDS", 0.2)

        async def slow(_organization_id: str) -> list[Any]:
            await asyncio.sleep(5)
            return []

        monkeypatch.setattr(acme.directory, "members_of", slow)
        assert await operate(acme, "demote", last)() == "identity_provider_unavailable"
        assert admins(acme) == [last]

    with_tenants(tenants, scenario)


def test_a_new_admin_does_not_count_until_the_change_is_made(migrated: str, tenants: list[TenantContext]) -> None:
    """Their role is there, but the change fails and takes it back: the last admin was not let go meanwhile."""

    async def scenario(acme: Tenant, _: Tenant) -> None:
        [last] = await people(acme, "last")
        [new] = await people(acme, "new", role="approver")
        reached, go_on = asyncio.Event(), asyncio.Event()
        end_sessions = acme.directory.end_sessions

        async def fails_late(user_id: UUID) -> None:
            if user_id == new.id:
                reached.set()
                await go_on.wait()
                raise tenancy.IdentityProviderUnavailable("down")
            await end_sessions(user_id)

        acme.directory.end_sessions = fails_late  # type: ignore[method-assign]
        promoting = asyncio.create_task(
            tenancy.set_member_roles(
                acme.work,
                acme.context,
                user_id=new.id,
                roles=frozenset({"tenant-admin"}),
                actor=SYSTEM,
                directory=acme.directory,
            )
        )
        await reached.wait()
        assert "tenant-admin" in new.roles
        demoting = asyncio.create_task(operate(acme, "demote", last)())
        await asyncio.sleep(0.5)
        go_on.set()

        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await promoting
        assert await demoting == "last_tenant_admin"
        assert admins(acme) == [last]

    with_tenants(tenants, scenario)


def test_a_wait_for_another_change_ends_as_a_refusal_that_a_retry_gets_past(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HORIZON_PG_STATEMENT_TIMEOUT_MS", "2000")

    async def scenario(acme: Tenant, _: Tenant) -> None:
        ana, bruno, _carla = await people(acme, "ana", "bruno", "carla")
        reached, go_on = acme.directory.pause("remove_member")
        removing = asyncio.create_task(operate(acme, "remove", ana)())
        await reached.wait()
        assert await operate(acme, "demote", bruno)() == "identity_provider_unavailable"
        go_on.set()
        assert await removing is None
        assert await operate(acme, "demote", bruno)() is None

    with_tenants(tenants, scenario)


def test_another_tenants_changes_do_not_wait(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        ana, _ = await people(acme, "ana", "bruno")
        carla, _ = await people(globex, "carla", "davi")
        reached, go_on = acme.directory.pause("remove_member")
        removing = asyncio.create_task(operate(acme, "remove", ana)())
        await reached.wait()
        async with asyncio.timeout(5):
            assert await operate(globex, "remove", carla)() is None
        go_on.set()
        assert await removing is None

    with_tenants(tenants, scenario)


def test_changes_of_every_kind_at_once_all_end(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        users = await people(acme, "a", "b", "c", "d")
        invited = [f"new{n}@example.test" for n in range(2)]
        for email in invited:
            await acme.make(await acme.ask_invite("tenant-admin", email=email))
        accepts = [await acme.ask_accept(acme.directory.of(email).id) for email in invited]
        again = await acme.ask_invite("viewer", email="late@example.test")
        async with asyncio.timeout(25):  # below the statement timeout that would end a wait
            outcomes = await asyncio.gather(
                *(operate(acme, what, user)() for user in users for what in ("demote", "remove")),
                *(acme.make(change) for change in (*accepts, again)),
                deactivate(acme, users[0]),
                tenancy.sync_members(acme.work, acme.context, actor=SYSTEM, directory=acme.directory),
            )
        assert outcomes[8:11] == [ChangeStatus.DONE] * 3
        assert admins(acme)
        listed, _ = await requests.list_members(acme.api, acme.context, PageParams(50, None))
        held = {str(user.id) for user in admins(acme)}
        assert held <= {each.user_id for each in listed if each.state is MemberState.ACTIVE}

    with_tenants(tenants, scenario)


# ---- the company's directory, over SCIM (issue #134) ------------------------------------------------------------- #


async def scim_out(tenant: Tenant, *users: User, active: bool = False) -> list[ScimUser]:
    """The company's directory provisions these people, as inactive unless it says otherwise."""
    await prove(tenant.api, tenant.context, "example.test")
    return [
        await scim_requests.create_person(tenant.api, tenant.context, Person(user.email, active=active), actor=SYSTEM)
        for user in users
    ]


async def scim_work(tenant: Tenant) -> None:
    while await apply_changes(tenant.work, tenant.context, actor=SYSTEM, directory=tenant.directory):
        pass


async def scim_reads(tenant: Tenant, user: ScimUser) -> bool:
    """What `active` answers."""
    return (await scim_requests.read_person(tenant.api, tenant.context, user.id)).has_access


def test_scim_never_shuts_out_the_last_admin(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        [last] = await people(acme, "last")
        bruno = acme.directory.user("bruno@example.test", acme.context.tenant_id, roles={"tenant-admin"})
        bruno.federated = True  # comes through the provider: no admin that counts
        await people(globex, "theirs")
        found = await scim_out(acme, last, bruno)

        await scim_work(acme)

        assert (last.enabled, last.sessions_ended, bruno.enabled) == (True, 0, False)
        assert await actions(acme, last) == ["member.deactivation_refused"]
        assert [await scim_reads(acme, each) for each in found] == [True, False]

    with_tenants(tenants, scenario)


def test_groups_never_take_the_last_admin(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        [last] = await people(acme, "last")
        bruno = acme.directory.user("bruno@example.test", acme.context.tenant_id, roles={"tenant-admin"})
        bruno.federated, bruno.providers = True, {f"t-{acme.context.tenant_id}"}
        found = await scim_out(acme, last, bruno, active=True)
        async with acme.api.transaction(acme.context) as connection:
            await connection.execute(
                text(
                    "INSERT INTO tenancy.sso_connections (tenant_id, provider, settings, pairs, enabled, sign_out, "
                    "version, status) VALUES (:tenant, 'okta', '{}', CAST(:pairs AS jsonb), true, false, 1, 'done')"
                ),
                {"tenant": acme.context.tenant_id, "pairs": '[{"group": "Admins", "role": "tenant-admin"}]'},
            )
        members, held = [{"value": str(each.id)} for each in found], set(last.roles)
        group = await scim_group_requests.create_group(
            acme.api, acme.context, created({"displayName": "Admins", "members": members}), actor=SYSTEM
        )
        await scim_group_requests.delete_group(acme.api, acme.context, group.id, actor=SYSTEM)
        while await apply_group_changes(acme.work, acme.context, actor=SYSTEM, directory=acme.directory):
            pass
        assert (last.roles, last.sessions_ended, bruno.roles) == (held, 0, set())

    with_tenants(tenants, scenario)


def test_two_admins_deactivated_at_once_leave_one(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        users = await people(acme, "ana", "bruno")
        found = await scim_out(acme, *users)
        await scim_work(acme)
        assert sorted(user.enabled for user in users) == [False, True]
        assert [await scim_reads(acme, each) for each in found] == [user.enabled for user in users]

    with_tenants(tenants, scenario)


def test_it_happens_once_there_is_another_admin(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        [last] = await people(acme, "last")
        [person] = await scim_out(acme, last)
        await scim_work(acme)

        async def next_day() -> None:
            await look_again(acme.work, acme.context, actor=SYSTEM, directory=acme.directory)

        await next_day()
        assert last.enabled and await actions(acme, last) == ["member.deactivation_refused"]  # said once
        await people(acme, "next")
        await next_day()
        assert not last.enabled and not await scim_reads(acme, person)
        assert await actions(acme, last) == ["member.deactivated", "member.deactivation_refused"]

    with_tenants(tenants, scenario)
