"""A company's directory says over SCIM that somebody left or joined a group (issue #591, ADR-0035), on a migrated
throwaway database and a real Keycloak, as in test_scim_access.py: the API's own code writes it, the identity worker's
own code makes it, and a second realm stands in for the company's provider.

It needs a realm imported from the current file. For one apart from the local stack's, set `HORIZON_TEST_KEYCLOAK`."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from scim_support import PATCH, prove
from test_access_revocation import events, refresh, support
from test_keycloak_sso import PLANNERS, VIEWERS, Customer, admin, caller, new_customer
from test_scim_access import KEY, SYSTEM, provision

from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.application import scim_group_requests as requests
from horizon.modules.tenancy.application.scim_group_access import apply_group_changes
from horizon.modules.tenancy.application.sso_changes import SsoWorker
from horizon.modules.tenancy.domain.scim import ScimUser
from horizon.modules.tenancy.domain.scim_groups import ScimGroup, created, patched
from horizon.modules.tenancy.domain.sso import Provider

__all__ = ["admin"]  # the fixture
pytestmark = pytest.mark.integration


@pytest.fixture
def customer(migrated: str, admin: Any) -> Iterator[Customer]:  # noqa: ANN401, F811
    yield new_customer(admin)


def send(customer: Customer, key: str, *members: ScimUser) -> ScimGroup:
    """The group as Entra ID sends it: its id says which one it is. The worker makes what follows."""
    body = {"displayName": "Synthetic", "externalId": key, "members": [{"value": str(each.id)} for each in members]}

    async def go(api: UnitOfWork, worker: SsoWorker) -> ScimGroup:
        group = await requests.create_group(api, customer.context, created(body), actor=KEY)
        await work(customer, worker)
        return group

    return customer.run(go)


def change(customer: Customer, group: ScimGroup, op: str, user: ScimUser) -> None:
    operation = {"op": op, "path": "members", "value": [{"value": str(user.id)}]}

    async def go(api: UnitOfWork, worker: SsoWorker) -> None:
        edit = patched({"schemas": [PATCH], "Operations": [operation]})
        await requests.change_group(api, customer.context, group.id, edit, actor=KEY)
        await work(customer, worker)

    customer.run(go)


async def work(customer: Customer, worker: SsoWorker) -> None:
    while await apply_group_changes(
        worker.unit_of_work,
        customer.context,
        actor=SYSTEM,
        directory=worker.directory,  # type: ignore[arg-type]
    ):
        pass


def held(customer: Customer, email: str) -> frozenset[str]:
    """The roles that Keycloak has for the account now, without a sign-in."""
    [account] = customer.accounts(email)

    async def go(_: UnitOfWork, worker: SsoWorker) -> frozenset[str]:
        return await worker.directory.roles_of(UUID(account["id"]))

    return customer.run(go)


def recorded(customer: Customer, subject: str) -> list[str]:
    return [each.action for each in events(customer.tenant.id) if each.target_id == subject]


@pytest.mark.parametrize("provider", [Provider.ENTRA, Provider.SAML])
def test_somebody_who_left_every_group_of_a_role_loses_it_and_is_signed_out(
    customer: Customer, provider: Provider
) -> None:
    customer.connect(provider, (PLANNERS, "demand-planner"), (VIEWERS, "viewer"))
    person, colleague = customer.person(PLANNERS, VIEWERS), customer.person(PLANNERS)
    first, theirs = customer.sign_in(person), customer.sign_in(colleague)
    subject = caller(first.tokens).user_id
    user, other = provision(customer, person.email), provision(customer, colleague.email)
    planners = send(customer, PLANNERS, user, other)
    send(customer, VIEWERS, user)
    assert refresh(first.tokens).status_code == 200  # the first sync changes nothing for who holds the roles

    change(customer, planners, "Remove", user)
    assert held(customer, person.email) == {"viewer"}
    assert refresh(first.tokens).status_code == 400 and refresh(theirs.tokens).status_code == 200
    assert recorded(customer, subject) == ["member.roles_changed"]

    # The provider has the last word: here it still sends the group, so what was taken comes back at the sign-in.
    assert caller(customer.sign_in(person).tokens).roles == {"demand-planner", "viewer"}
    customer.keycloak.set_customer_groups(person, VIEWERS)
    assert caller(customer.sign_in(person).tokens).roles == {"viewer"}


def test_a_role_stays_when_a_pair_names_a_group_never_sent(customer: Customer) -> None:
    customer.connect(Provider.ENTRA, (PLANNERS, "demand-planner"), (VIEWERS, "demand-planner"))
    person = customer.person(PLANNERS)
    first = customer.sign_in(person)
    user = provision(customer, person.email)
    planners = send(customer, PLANNERS, user)
    change(customer, planners, "Remove", user)
    assert held(customer, person.email) == {"demand-planner"}
    assert refresh(first.tokens).status_code == 400  # the provider is asked now
    customer.keycloak.set_customer_groups(person)
    customer.sign_in(person)
    assert held(customer, person.email) == frozenset()


def test_somebody_who_joined_is_signed_out_and_the_sign_in_gives_the_role(customer: Customer) -> None:
    customer.connect(Provider.ENTRA, (PLANNERS, "demand-planner"), (VIEWERS, "viewer"))
    person = customer.person(VIEWERS)
    first = customer.sign_in(person)
    subject = caller(first.tokens).user_id
    user = provision(customer, person.email)
    planners = send(customer, PLANNERS)
    customer.keycloak.set_customer_groups(person, VIEWERS, PLANNERS)
    change(customer, planners, "Add", user)
    assert held(customer, person.email) == {"viewer"} and refresh(first.tokens).status_code == 400
    assert recorded(customer, subject) == ["member.signed_out"]
    assert caller(customer.sign_in(person).tokens).roles == {"demand-planner", "viewer"}


def test_a_member_with_a_horizon_password_keeps_role_and_session(customer: Customer) -> None:
    customer.connect(Provider.ENTRA, (PLANNERS, "demand-planner"), (VIEWERS, "viewer"))
    member = customer.keycloak.user(customer.organization_id, roles=("demand-planner",), tenant_id=customer.tenant.id)

    async def own_the_domain(api: UnitOfWork, _: SsoWorker) -> None:
        await prove(api, customer.context, member.email.partition("@")[2])

    customer.run(own_the_domain)
    login = support.browser_login(member)
    assert login.tokens is not None
    user = provision(customer, member.email)
    planners = send(customer, PLANNERS, user)
    change(customer, planners, "Remove", user)
    send(customer, VIEWERS, user)
    assert held(customer, member.email) == {"demand-planner"} and refresh(login.tokens).status_code == 200
    assert recorded(customer, caller(login.tokens).user_id) == []
