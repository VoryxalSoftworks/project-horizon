"""A company's directory says over SCIM that somebody is out, or back (issue #134, ADR-0033), on a migrated throwaway
database and a real Keycloak. The API's own code writes it and the identity worker's own code makes it. A second realm
stands in for the company's provider, as in test_keycloak_sso.py: what the real services send is tried by a person
(docs/04-operations/customer-provisioning.md).

It needs a realm imported from the current file. For one apart from the local stack's, set `HORIZON_TEST_KEYCLOAK`."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest
from scim_support import prove
from sqlalchemy import text
from test_access_revocation import events, refresh, support
from test_keycloak_sso import PLANNERS, Customer, admin, caller, new_customer

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import scim_requests
from horizon.modules.tenancy.application.scim_access import apply_changes, look_again
from horizon.modules.tenancy.application.sso_changes import SsoWorker
from horizon.modules.tenancy.domain.scim import Person, ScimUser
from horizon.modules.tenancy.domain.sso import Provider

__all__ = ["admin"]  # the fixture
pytestmark = pytest.mark.integration

KEY = Actor.api_key("00000000-0000-4000-8000-000000000134")
SYSTEM = Actor.system("t-synthetic:scim-apply:people")


@pytest.fixture
def customer(migrated: str, admin: Any) -> Iterator[Customer]:  # noqa: ANN401, F811
    yield new_customer(admin)


def provision(customer: Customer, email: str) -> ScimUser:
    async def go(api: UnitOfWork, _: SsoWorker) -> ScimUser:
        return await scim_requests.create_person(api, customer.context, Person(email), actor=KEY)

    return customer.run(go)


def set_active(customer: Customer, user: ScimUser, active: bool) -> None:  # noqa: FBT001
    """As the directory asks, and the worker makes it."""

    async def go(api: UnitOfWork, worker: SsoWorker) -> None:
        def change(person: Person) -> Person:
            return Person(person.user_name, active=active)

        await scim_requests.change_person(api, customer.context, user.id, change, actor=KEY)
        while await apply_changes(worker.unit_of_work, customer.context, actor=SYSTEM, directory=worker.directory):
            pass

    customer.run(go)


def is_out(customer: Customer, person: Any, tokens: dict[str, str]) -> bool:  # noqa: ANN401
    """The session has ended, and nobody signs in again."""
    return refresh(tokens).status_code == 400 and customer.sign_in(person).tokens is None


@pytest.mark.parametrize("provider", [Provider.ENTRA, Provider.SAML])
def test_a_deactivated_person_is_out_and_can_come_back(customer: Customer, provider: Provider) -> None:
    customer.connect(provider, (PLANNERS, "demand-planner"))
    person, colleague = customer.person(PLANNERS), customer.person(PLANNERS)
    first, theirs = customer.sign_in(person), customer.sign_in(colleague)
    subject = caller(first.tokens).user_id
    user = provision(customer, person.email)
    assert refresh(first.tokens).status_code == 200  # being provisioned changes nothing

    set_active(customer, user, False)
    assert is_out(customer, person, first.tokens)
    assert refresh(theirs.tokens).status_code == 200

    set_active(customer, user, True)
    again = caller(customer.sign_in(person).tokens)
    assert (again.user_id, again.roles) == (subject, {"demand-planner"})  # the same account, so the same history
    recorded = [each.action for each in events(customer.tenant.id) if each.target_id == subject]
    assert sorted(recorded) == ["member.deactivated", "member.reactivated"]


def test_a_member_with_a_horizon_password_is_out_too(customer: Customer) -> None:
    member = customer.keycloak.user(customer.organization_id, tenant_id=customer.tenant.id)

    async def own_the_domain(api: UnitOfWork, _: SsoWorker) -> None:
        await prove(api, customer.context, member.email.partition("@")[2])

    customer.run(own_the_domain)
    login = support.browser_login(member)
    assert login.tokens is not None
    user = provision(customer, member.email)

    set_active(customer, user, False)
    assert refresh(login.tokens).status_code == 400 and support.browser_login(member).tokens is None
    set_active(customer, user, True)
    # The realm's rule: an account's user name is its address, once anything of it is written.
    assert support.browser_login(replace(member, username=member.email)).tokens is not None


def test_scim_never_lets_in_whom_an_operator_shut_out(customer: Customer) -> None:
    customer.connect()
    person = customer.person()
    subject = UUID(caller(customer.sign_in(person).tokens).user_id)
    user = provision(customer, person.email)
    set_active(customer, user, False)

    async def deactivate(_: UnitOfWork, worker: SsoWorker) -> None:
        await tenancy.deactivate_user(
            worker.unit_of_work,
            user_id=subject,
            actor=Actor.operator("deactivate-user"),
            directory=worker.directory,
            contexts=TenantContext,
        )

    customer.run(deactivate)
    set_active(customer, user, True)
    assert customer.sign_in(person).tokens is None


def test_the_people_of_a_removed_domain_stay_out(customer: Customer) -> None:
    customer.connect()
    person = customer.person()
    customer.sign_in(person)
    user = provision(customer, person.email)
    set_active(customer, user, False)

    async def give_up(api: UnitOfWork, worker: SsoWorker) -> bool:
        async with api.transaction(customer.context) as connection:
            await connection.execute(text("UPDATE tenancy.sso_domains SET state = 'removing'"))
        await worker.apply(customer.context, actor=SYSTEM)
        async with api.transaction(customer.context) as connection:
            return bool((await connection.execute(text("SELECT shut_out FROM tenancy.scim_users"))).scalar_one())

    assert not customer.run(give_up)


def test_somebody_inactive_who_signs_in_for_the_first_time_is_caught_daily(customer: Customer) -> None:
    customer.connect()
    person = customer.person()
    user = provision(customer, person.email)
    set_active(customer, user, False)
    first = customer.sign_in(person)  # the provider admits them all the same
    assert first.tokens is not None

    async def next_day(_: UnitOfWork, worker: SsoWorker) -> int:
        return await look_again(worker.unit_of_work, customer.context, actor=SYSTEM, directory=worker.directory)

    assert customer.run(next_day) == 1
    assert is_out(customer, person, first.tokens)


def test_the_same_address_never_reaches_another_tenants_account(customer: Customer, admin: Any) -> None:  # noqa: ANN401, F811
    """An account at the company's domain that is a member of another tenant only."""
    other = new_customer(admin)
    consultant = admin.user(other.organization_id, tenant_id=other.tenant.id)

    async def own_the_domain(api: UnitOfWork, _: SsoWorker) -> None:
        await prove(api, customer.context, consultant.email.partition("@")[2])

    customer.run(own_the_domain)
    login = support.browser_login(consultant)
    set_active(customer, provision(customer, consultant.email), False)
    assert refresh(login.tokens).status_code == 200
    assert not [each for each in events(customer.tenant.id) if each.target_id == consultant.id]


def test_two_at_once_are_both_made(customer: Customer) -> None:
    customer.connect()
    people = [customer.person() for _ in range(3)]
    logins = [customer.sign_in(each) for each in people]
    users = [provision(customer, each.email) for each in people]

    async def all_out(api: UnitOfWork, worker: SsoWorker) -> None:
        for each in users:
            await scim_requests.delete_person(api, customer.context, each.id, actor=KEY)
        runs = (
            apply_changes(worker.unit_of_work, customer.context, actor=SYSTEM, directory=worker.directory)
            for _ in range(2)
        )
        await asyncio.gather(*runs)

    customer.run(all_out)
    assert all(refresh(each.tokens).status_code == 400 for each in logins)
