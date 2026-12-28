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
from temporalio.worker import Worker
from test_ingestion import grants, new_tenant, runtime

from horizon.core.db_roles import API, IDENTITY
from horizon.core.http.preconditions import Precondition
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantWorkflows
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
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
from horizon.modules.tenancy.workflows.member_change_starter import start_member_change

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


def test_an_invitation_frees_an_address_that_the_tenants_own_provider_holds(
    migrated: str, tenants: list[TenantContext]
) -> None:
    """An account made for an address outside the tenant's domains is in no organization (issue #37). Another tenant's
    is not touched."""

    async def scenario(acme: Tenant, globex: Tenant) -> None:
        directory = acme.directory
        own, others = (directory.organizations[each.context.tenant_id].alias for each in (acme, globex))
        squatter = directory.user(EMAIL, federated=True, providers={own})
        directory.user("theirs@example.test", federated=True, providers={others})

        # Linked to the provider by hand, and removed later: it has a password, so it is somebody's.
        directory.user("linked@example.test", federated=True, providers={own}, password=True)

        invited = await acme.ask_invite("viewer")
        kept = await acme.ask_invite("viewer", email="linked@example.test")
        refused = await acme.ask_invite("viewer", email="theirs@example.test")

        assert await acme.make(invited) is ChangeStatus.DONE
        assert directory.of(EMAIL).id != squatter.id and squatter.id not in directory.users
        assert await acme.make(kept) is ChangeStatus.FAILED and directory.of("linked@example.test")
        assert await acme.make(refused) is ChangeStatus.FAILED
        assert await acme.outcome(refused) == ("failed", "invitation_not_possible")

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


async def _waits(task: asyncio.Task[ChangeStatus]) -> None:
    """The task has begun and waits for the lock that another change holds."""
    await asyncio.sleep(0.5)
    assert not task.done()


@pytest.mark.parametrize("first", ["roles", "removal"])
def test_roles_never_follow_a_user_to_another_tenant(migrated: str, tenants: list[TenantContext], first: str) -> None:
    """acme makes the user an admin and removes them at once, and globex invites them: whichever is first, they hold
    nothing in globex before they accept."""

    async def scenario(acme: Tenant, globex: Tenant) -> None:
        await acme.joined("viewer")
        roles, removal = await acme.ask_roles("tenant-admin"), await acme.ask_removal()
        acme.directory.user("boss@example.test", acme.context.tenant_id, roles={"tenant-admin"})  # who is left
        order = [roles, removal] if first == "roles" else [removal, roles]
        reached, go_on = acme.directory.pause("grant_roles" if first == "roles" else "remove_member")
        leading = asyncio.create_task(acme.make(order[0]))
        await reached.wait()
        following = asyncio.create_task(acme.make(order[1]))
        await _waits(following)
        go_on.set()
        await asyncio.gather(leading, following)
        assert await acme.outcome(removal) == ("done", None)

        assert await globex.make(await globex.ask_invite("viewer")) is ChangeStatus.DONE
        user = acme.directory.of(EMAIL)
        assert (user.organizations, user.roles) == ({f"kc-{globex.context.tenant_id}"}, set())

    with_tenants(tenants, scenario)


def test_a_demotion_while_the_invitation_is_accepted_is_not_lost(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.make(await acme.ask_invite("tenant-admin"))
        user = acme.directory.of(EMAIL)
        acme.directory.user("boss@example.test", acme.context.tenant_id, roles={"tenant-admin"})  # who is left
        accept, demotion = await acme.ask_accept(user.id), await acme.ask_roles("viewer")
        reached, go_on = acme.directory.pause("grant_roles")
        accepting = asyncio.create_task(acme.make(accept))
        await reached.wait()
        demoting = asyncio.create_task(acme.make(demotion))
        await _waits(demoting)
        go_on.set()
        assert await asyncio.gather(accepting, demoting) == [ChangeStatus.DONE, ChangeStatus.DONE]
        member = await acme.member()
        assert user.roles == member.roles == {"viewer"} and member.state is MemberState.ACTIVE

    with_tenants(tenants, scenario)


def test_an_invitation_repeated_while_it_is_accepted_leaves_the_member(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.make(await acme.ask_invite("viewer"))
        user = acme.directory.of(EMAIL)
        accept, again = await acme.ask_accept(user.id), await acme.ask_invite("tenant-admin")
        reached, go_on = acme.directory.pause("grant_roles")
        accepting = asyncio.create_task(acme.make(accept))
        await reached.wait()
        inviting = asyncio.create_task(acme.make(again))
        await _waits(inviting)
        go_on.set()
        assert await asyncio.gather(accepting, inviting) == [ChangeStatus.DONE, ChangeStatus.FAILED]
        assert await acme.outcome(again) == ("failed", "member_exists")
        member = await acme.member()
        assert (member.state, member.roles, user.roles) == (MemberState.ACTIVE, {"viewer"}, {"viewer"})

    with_tenants(tenants, scenario)


def test_an_invitation_cancelled_before_its_mail_stays_cancelled(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        invitation = await acme.ask_invite("tenant-admin")
        acme.directory.fail = ["mail_access_link"]
        with pytest.raises(tenancy.IdentityProviderUnavailable):
            await acme.make(invitation)
        assert await acme.make(await acme.ask_removal()) is ChangeStatus.DONE

        assert await acme.make(invitation) is ChangeStatus.FAILED  # the next attempt of the same activity
        assert await acme.outcome(invitation) == ("failed", "invitation_not_found")
        user = acme.directory.of(EMAIL)
        assert (user.organizations, user.links) == (set(), 0)

    with_tenants(tenants, scenario)


def test_a_member_deleted_at_the_identity_provider_can_be_removed(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.joined("viewer")
        acme.directory.users.clear()
        assert await acme.make(await acme.ask_removal()) is ChangeStatus.DONE
        assert (await requests.list_members(acme.api, acme.context, _page()))[0] == []

    with_tenants(tenants, scenario)


def test_an_invitation_whose_account_is_gone_is_sent_to_a_new_one(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        await acme.make(await acme.ask_invite("viewer"))
        before = await acme.member()
        acme.directory.users.clear()
        assert await acme.make(await acme.ask_invite("approver")) is ChangeStatus.DONE
        after, user = await acme.member(), acme.directory.of(EMAIL)
        assert (after.id, after.user_id, after.roles) == (before.id, str(user.id), {"approver"})

    with_tenants(tenants, scenario)


def test_a_lost_change_keeps_no_address(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Tenant, _: Tenant) -> None:
        async with acme.api.transaction(acme.context) as connection:
            await connection.execute(
                text(
                    "INSERT INTO tenancy.member_changes"
                    " (tenant_id, id, member_id, kind, email, locale, roles, requested_by, created_at)"
                    " VALUES (:tenant, :id, :id, 'invite', 'lost@example.test', 'en', '{viewer}', 'x',"
                    " now() - interval '2 hours')"
                ),
                {"tenant": acme.context.tenant_id, "id": uuid4()},
            )
        await acme.make(await acme.ask_invite("viewer"))  # the tenant's next change ends it
        async with acme.api.transaction(acme.context) as connection:
            query = text(
                "SELECT status, error_code FROM tenancy.member_changes WHERE email IS NULL ORDER BY created_at"
            )
            assert [tuple(row) for row in await connection.execute(query)] == [
                ("failed", "change_lost"),
                ("done", None),
            ]

    with_tenants(tenants, scenario)


def test_a_change_the_identity_provider_refuses_the_worker_ends_as_not_made(
    migrated: str, tenants: list[TenantContext]
) -> None:
    """The whole workflow, for a deployment fault that no retry gets past."""

    async def scenario(acme: Tenant, _: Tenant) -> None:
        async def refuse(_email: str) -> None:
            raise tenancy.IdentityProviderRefused("the identity provider refused the members client")

        acme.directory.find_account = refuse  # type: ignore[method-assign]
        client = await connect(load_settings())
        change = await acme.ask_invite("viewer")
        async with Worker(
            client,
            task_queue=tenancy.IDENTITY_TASK_QUEUE,
            workflows=tenancy.WORKFLOWS,
            activities=list(tenancy.member_activities(acme.work, acme.directory)),
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(acme.work))],
        ):
            workflows = TenantWorkflows(client, grants(), StartedRuns.in_postgres(acme.api))
            await start_member_change(workflows, acme.context, change)
            await start_member_change(workflows, acme.context, change)  # starting it again starts nothing
            async with asyncio.timeout(30):
                while (await acme.outcome(change))[0] == "running":
                    await asyncio.sleep(0.1)
        assert await acme.outcome(change) == ("failed", "change_not_made")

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
        synced = await tenancy.sync_members(acme.work, acme.context, actor=SYSTEM, directory=acme.directory)
        assert (synced.members, synced.corrections) == (2, 1)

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
