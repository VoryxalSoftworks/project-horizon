"""What the identity worker refuses, repeats and leaves behind (issue #77, ADR-0023), on a migrated throwaway database
as `identity_rt`, with the identity provider in memory. The real Keycloak is in test_members_api.py.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from members_support import InMemoryDirectory
from sqlalchemy import text
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import API, IDENTITY
from horizon.core.http.preconditions import Precondition
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import member_requests as requests
from horizon.modules.tenancy.application.member_changes import apply_change, fail_change
from horizon.modules.tenancy.domain.errors import MemberChangeNotFound
from horizon.modules.tenancy.domain.members import (
    CHANGE_BUDGET,
    ChangeKind,
    ChangeStatus,
    Member,
    MemberChange,
    MemberState,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ADMIN = Actor.user("the-admin")
SYSTEM = Actor.system("t-x:member-change:y")
ANY = Precondition(frozenset({"*"}))
EMAIL = "ana@example.test"


class Tenant:
    """A tenant whose admin asks through the API's role and whose changes the identity worker's role makes."""

    def __init__(self, api: UnitOfWork, work: UnitOfWork, context: TenantContext, directory: InMemoryDirectory) -> None:
        self.api, self.work, self.context, self.directory = api, work, context, directory

    async def _start(self, _context: TenantContext, _change_id: UUID) -> None:
        return None  # each test makes the change itself

    async def ask_invite(self, *roles: str, email: str = EMAIL, locale: str = "en") -> UUID:
        async with self.api.transaction(self.context) as connection:
            change = await requests.request_invitation_in(
                connection, self.context, email=email, roles=frozenset(roles), locale=locale, actor=ADMIN
            )
        return change.id

    async def ask_accept(self, user_id: UUID) -> UUID:
        actor = Actor.user(str(user_id))
        return (await requests.accept_invitation(self.api, self._start, self.context, actor=actor)).id

    async def ask_roles(self, *roles: str) -> UUID:
        member = await self.member()
        change = await requests.request_roles(
            self.api, self._start, self.context, member.id, frozenset(roles), expected=ANY, actor=ADMIN
        )
        return change.id

    async def ask_removal(self) -> UUID:
        member = await self.member()
        return (await requests.request_removal(self.api, self._start, self.context, member.id, actor=ADMIN)).id

    async def make(self, change_id: UUID) -> ChangeStatus:
        return await apply_change(self.work, self.context, change_id, actor=SYSTEM, directory=self.directory)

    async def outcome(self, change_id: UUID) -> tuple[str, str | None]:
        change = await requests.get_member_change(self.api, self.context, change_id)
        return change.status.value, change.error_code

    async def member(self) -> Member:
        found, _ = await requests.list_members(self.api, self.context, _page())
        return found[0]

    async def joined(self, *roles: str) -> Member:
        await self.make(await self.ask_invite(*roles))
        await self.make(await self.ask_accept(self.directory.of(EMAIL).id))
        return await self.member()


def _page():  # noqa: ANN202
    from horizon.core.http.pagination import PageParams

    return PageParams(10, None)


def with_tenants(tenants: list[TenantContext], scenario: Callable[[Tenant, Tenant], Awaitable[None]]) -> None:
    async def run() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        directory = InMemoryDirectory(acme.tenant_id, globex.tenant_id)
        async with runtime(API) as (api, _), runtime(IDENTITY) as (work, _):
            await scenario(Tenant(api, work, acme, directory), Tenant(api, work, globex, directory))

    asyncio.run(run())


@pytest.mark.parametrize("step", ["find_account", "add_member", "mail_access_link"])
def test_an_invitation_that_failed_in_between_is_completed(
    migrated: str, tenants: list[TenantContext], step: str
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        change = await acme.ask_invite("viewer")
        acme.directory.fail = [step]
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await acme.make(change)
        assert await acme.outcome(change) == ("running", None)

        assert await acme.make(change) is ChangeStatus.DONE
        user = acme.directory.of(EMAIL)
        assert len(acme.directory.users) == 1 and (user.links, user.roles, user.locale) == (1, set(), "en")
        member = await acme.member()
        assert (member.user_id, member.state, member.roles) == (str(user.id), MemberState.INVITED, {"viewer"})
        assert await acme.make(change) is ChangeStatus.DONE and user.links == 1  # finished: nothing again

    with_tenants(tenants, scenario)


def test_an_address_that_cannot_be_invited_is_refused_without_saying_why(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        directory = acme.directory
        directory.user("elsewhere@example.test", globex.context.tenant_id, roles={"viewer"})
        directory.user("disabled@example.test", enabled=False)
        directory.user("federated@example.test", federated=True)
        for name in ("elsewhere", "disabled", "federated", "refused"):
            change = await acme.ask_invite("tenant-admin", email=f"{name}@example.test")
            assert await acme.make(change) is ChangeStatus.FAILED
            assert await acme.outcome(change) == ("failed", "invitation_not_possible"), name
        assert directory.of("elsewhere@example.test").roles == {"viewer"}
        assert sum(user.links for user in directory.users.values()) == 0

    with_tenants(tenants, scenario)


def test_a_member_the_list_does_not_have_is_not_invited(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        user = acme.directory.user(EMAIL, acme.context.tenant_id, roles={"tenant-admin"})
        change = await acme.ask_invite("viewer")
        await acme.make(change)
        assert await acme.outcome(change) == ("failed", "member_exists")
        assert user.roles == {"tenant-admin"}

    with_tenants(tenants, scenario)


def test_old_roles_never_come_along(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        user = acme.directory.user(EMAIL, roles={"tenant-admin"})  # left another tenant with its roles
        await globex.make(await globex.ask_invite("viewer"))
        assert (user.roles, user.sessions_ended) == (set(), 1)
        await globex.make(await globex.ask_accept(user.id))
        assert (user.roles, user.sessions_ended) == ({"viewer"}, 1)  # accepting ends no session

    with_tenants(tenants, scenario)


def test_two_tenants_inviting_one_address_leave_it_in_one(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        asked = [(tenant, await tenant.ask_invite("viewer")) for tenant in (acme, globex)]
        ended = await asyncio.gather(*(tenant.make(change) for tenant, change in asked))
        assert sorted(status.value for status in ended) == ["done", "failed"]
        assert len(acme.directory.of(EMAIL).organizations) == 1

    with_tenants(tenants, scenario)


def test_a_change_made_from_old_roles_fails(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.joined("viewer")
        first, second = await acme.ask_roles("approver"), await acme.ask_roles("contributor")  # both see `viewer`
        assert await acme.make(first) is ChangeStatus.DONE
        assert await acme.make(second) is ChangeStatus.FAILED
        assert await acme.outcome(second) == ("failed", "member_changed")
        assert acme.directory.of(EMAIL).roles == {"approver"}

    with_tenants(tenants, scenario)


def test_a_role_change_that_failed_leaves_the_old_roles_and_is_completed(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.joined("viewer")
        change = await acme.ask_roles("approver")
        acme.directory.fail = ["grant_roles"]
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await acme.make(change)
        assert (await acme.member()).roles == acme.directory.of(EMAIL).roles == {"viewer"}
        assert await acme.make(change) is ChangeStatus.DONE
        assert (await acme.member()).roles == acme.directory.of(EMAIL).roles == {"approver"}

    with_tenants(tenants, scenario)


def test_the_roles_of_an_invitation_change_before_it_is_accepted(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.make(await acme.ask_invite("tenant-admin"))
        user = acme.directory.of(EMAIL)
        assert await acme.make(await acme.ask_roles("viewer")) is ChangeStatus.DONE
        assert user.roles == set() and (await acme.member()).state is MemberState.INVITED
        await acme.make(await acme.ask_accept(user.id))
        assert user.roles == {"viewer"}

    with_tenants(tenants, scenario)


def test_a_removal_wins_over_what_was_asked_before(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.joined("viewer")
        roles, removal = await acme.ask_roles("tenant-admin"), await acme.ask_removal()
        assert await acme.make(removal) is ChangeStatus.DONE
        assert await acme.make(roles) is ChangeStatus.FAILED
        assert await acme.outcome(roles) == ("failed", "member_not_found")
        user = acme.directory.of(EMAIL)
        assert (user.organizations, user.roles) == (set(), {"viewer"})

    with_tenants(tenants, scenario)


def test_a_change_of_another_tenant_is_not_found(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, globex: Tenant) -> None:
        change = await acme.ask_invite("viewer")
        with pytest.raises(MemberChangeNotFound):
            await globex.make(change)
        with pytest.raises(MemberChangeNotFound):
            await fail_change(globex.work, globex.context, change, "change_not_made")
        assert await acme.outcome(change) == ("running", None)
        assert acme.directory.users == {}

    with_tenants(tenants, scenario)


def test_the_operators_commands_keep_the_list(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        user = acme.directory.user(EMAIL, acme.context.tenant_id, roles={"viewer"})
        gone = await acme.ask_invite("viewer", email="pending@example.test")
        await acme.make(gone)
        assert await tenancy.sync_members(acme.work, acme.context, directory=acme.directory) == 2

        async def states() -> dict[str | None, tuple[str, list[str]]]:
            found, _ = await requests.list_members(acme.api, acme.context, _page())
            return {each.email: (each.state.value, sorted(each.roles)) for each in found}

        pending = {"pending@example.test": ("invited", ["viewer"])}
        assert await states() == {EMAIL: ("active", ["viewer"]), **pending}
        await tenancy.set_member_roles(
            acme.work,
            acme.context,
            user_id=user.id,
            roles=frozenset({"approver"}),
            actor=SYSTEM,
            directory=acme.directory,
        )
        assert await states() == {EMAIL: ("active", ["approver"]), **pending}
        await tenancy.deactivate_user(
            acme.work, user_id=user.id, actor=SYSTEM, directory=acme.directory, contexts=TenantContext
        )
        assert await states() == {EMAIL: ("disabled", ["approver"]), **pending}
        await tenancy.remove_member(acme.work, acme.context, user_id=user.id, actor=SYSTEM, directory=acme.directory)
        assert await states() == pending

    with_tenants(tenants, scenario)


def test_the_api_cannot_write_members_or_end_a_change(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.joined("viewer")
        for statement in (
            "UPDATE tenancy.members SET roles = '{tenant-admin}'",
            "DELETE FROM tenancy.members",
            "UPDATE tenancy.member_changes SET status = 'done'",
        ):
            with pytest.raises(Exception, match="permission denied"):
                async with acme.api.transaction(acme.context) as connection:
                    await connection.execute(text(statement))
        with pytest.raises(Exception, match="permission denied"):  # the worker never changes what was asked
            async with acme.work.transaction(acme.context) as connection:
                await connection.execute(text("UPDATE tenancy.member_changes SET roles = '{tenant-admin}'"))

    with_tenants(tenants, scenario)


def test_a_change_that_outlived_its_budget_reads_as_failed() -> None:
    asked = datetime(2026, 12, 23, tzinfo=UTC)
    change = MemberChange(uuid4(), uuid4(), ChangeKind.REMOVE, "the-admin", asked)
    assert change.outcome(asked + CHANGE_BUDGET) == (ChangeStatus.RUNNING, None)
    late = asked + CHANGE_BUDGET + timedelta(seconds=1)
    assert change.outcome(late) == (ChangeStatus.FAILED, "change_lost")
