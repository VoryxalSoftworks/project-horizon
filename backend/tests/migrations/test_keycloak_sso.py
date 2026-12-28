"""Customers signing in through their own identity provider (issue #37, ADR-0032), on a migrated throwaway database and
a real Keycloak: the connection is asked for as the API does and made by the identity worker's own code. A second realm
stands in for the customer's provider, over OIDC and SAML. It answers in the shape of Entra ID (groups as ids) and of
Google (`hd`), which proves this side only: what the real services send is tried by a person
(docs/04-operations/customer-sso.md).

It needs a realm imported from the current file. For one apart from the local stack's, set `HORIZON_TEST_KEYCLOAK`."""

from __future__ import annotations

import asyncio
import base64
import html
import json
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from test_access_revocation import admin, events, new_tenant, refresh, support

from horizon.core.database import create_database_engine
from horizon.core.db_roles import API, IDENTITY
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.errors import Unauthenticated
from horizon.core.http.preconditions import Precondition
from horizon.core.settings import load_settings
from horizon.core.temporal import tenant_keys
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import sso_outsiders
from horizon.modules.tenancy.application import sso_requests as requests
from horizon.modules.tenancy.application.sso_changes import SsoWorker
from horizon.modules.tenancy.application.sso_outsiders import delete_outsiders
from horizon.modules.tenancy.domain.sso import (
    Connection,
    Endpoints,
    GroupRole,
    Provider,
    ProviderSettings,
    SsoStatus,
    certificate_of,
)

__all__ = ["admin"]  # the fixture
pytestmark = pytest.mark.integration

ADMIN = Actor.user("a-tenant-admin")
SYSTEM = Actor.system("t-synthetic:sso-change:1")
ANY = Precondition(frozenset({"*"}))
PLANNERS, VIEWERS = str(uuid.uuid4()), str(uuid.uuid4())  # as Entra ID names groups


async def _nothing(_context: TenantContext) -> None:
    """The workflow's start: these tests run its activity's code themselves."""


@dataclass
class Customer:
    """A tenant, its proven domain, and what its admin and the identity worker do."""

    keycloak: Any  # keycloak_support.Admin
    tenant: tenancy.Tenant
    organization_id: str
    domain: str

    @property
    def context(self) -> TenantContext:
        return TenantContext(self.tenant.id)

    @asynccontextmanager
    async def runtime(self, records: frozenset[str] | None = None) -> AsyncIterator[tuple[UnitOfWork, SsoWorker]]:
        """The API's unit of work, and the identity worker. `records`: the TXT records of every name."""
        settings = load_settings(local_database_role=IDENTITY)
        api, identity = (create_database_engine(each) for each in (load_settings(local_database_role=API), settings))
        keys = tenant_keys(settings)
        assert keys is not None

        async def look_up(_name: str) -> frozenset[str]:
            return records or frozenset()

        def stand_in(_settings: ProviderSettings) -> Endpoints:
            at = self.keycloak.customer_issuer()
            oidc = f"{at}/protocol/openid-connect"
            return Endpoints(at, f"{oidc}/auth", f"{oidc}/token", f"{oidc}/certs")

        try:
            async with httpx.AsyncClient(timeout=20) as http:
                directory = tenancy.KeycloakSso.for_members(settings, http)
                yield UnitOfWork(api), SsoWorker(UnitOfWork(identity), directory, look_up, keys, stand_in)
        finally:
            await api.dispose()
            await identity.dispose()

    def run[T](self, scenario: Callable[[UnitOfWork, SsoWorker], Coroutine[Any, Any, T]]) -> T:
        async def go() -> T:
            async with self.runtime() as (api, worker):
                return await scenario(api, worker)

        return asyncio.run(go())

    def prove(self, name: str) -> tuple[str, str | None]:
        """Add the domain, publish its record and have it checked. Its state and why it was not proven."""

        async def go() -> tuple[str, str | None]:
            async with self.runtime() as (api, _):
                domain = await requests.add_domain(api, self.context, name, actor=ADMIN)
                await requests.verify_domain(api, _nothing, self.context, domain.id)
            async with self.runtime(frozenset({domain.record_value, "v=spf1 -all"})) as (api, worker):
                await worker.apply(self.context, actor=SYSTEM)
                found = await requests.read_sso(api, self.context)
            [checked] = [each for each in found.domains if each.id == domain.id]
            return checked.state.value, checked.error_code

        return asyncio.run(go())

    def connect(
        self,
        provider: Provider = Provider.ENTRA,
        *pairs: tuple[str, str],
        enabled: bool = True,
        **settings: Any,  # noqa: ANN401
    ) -> tuple[SsoStatus, str | None]:
        """Ask for the connection, and have it made. How it ended."""
        if provider is Provider.SAML:
            at = self.keycloak.customer_issuer()
            given = ProviderSettings(
                provider,
                entity_id=at,
                sign_in_url=f"{at}/protocol/saml",
                certificates=(certificate_of(self.keycloak.certificate()),),
            )
        else:
            given = ProviderSettings(provider, client_id="horizon-broker", directory_id=str(uuid.UUID(int=1)))
        given = replace(given, **settings)

        async def scenario(api: UnitOfWork, worker: SsoWorker) -> tuple[SsoStatus, str | None]:
            await requests.request_connection(
                api,
                worker.keys,
                _nothing,
                self.context,
                settings=given,
                pairs=tuple(GroupRole(*pair) for pair in pairs),
                enabled=enabled,
                secret=None if provider is Provider.SAML else support.BROKER_SECRET,
                secret_ends_on=None,
                expected=ANY,
                actor=ADMIN,
            )
            await worker.apply(self.context, actor=SYSTEM)
            found: Connection | None = (await requests.read_sso(api, self.context)).connection
            assert found is not None
            return found.status, found.error_code

        self.keycloak.track(f"/identity-provider/instances/{self.tenant.slug}")
        return self.run(scenario)

    def person(self, *groups: str, email: str | None = None, **values: object) -> Any:  # noqa: ANN401
        """Somebody at the customer's provider."""
        email = email or f"{secrets.token_hex(5)}@{self.domain}"
        user = replace(self.keycloak.customer_user(self.organization_id, self.tenant.id, email=email), email=email)
        self.keycloak.set_customer_groups(user, *groups)
        if values:
            self.keycloak.set_customer_user(user, **values)
        return user

    def sign_in(self, user: Any) -> Any:  # noqa: ANN401 - keycloak_support.LoginResult
        """As the web app's `/sso/<slug>` does, in a new browser."""
        with support.Browser() as browser:
            result = browser.sign_in(
                user, scope="openid profile organization:*", parameters={"kc_idp_hint": self.tenant.slug}
            )
        self.keycloak.broker_user(self.tenant.slug, user)  # deleted when the tests end
        return result

    def accounts(self, email: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.keycloak.get("/users", email=email, exact="true")
        return found


def new_customer(keycloak: Any) -> Customer:  # noqa: ANN401
    """A tenant with an admin who has a Horizon account, and one proven domain."""
    keycloak.customer_issuer()
    tenant, organization_id = new_tenant(keycloak)
    keycloak.user(organization_id, roles=("tenant-admin",), tenant_id=tenant.id)
    customer = Customer(keycloak, tenant, organization_id, f"{secrets.token_hex(5)}.example.test")
    assert customer.prove(customer.domain) == ("proven", None)
    return customer


@pytest.fixture
def customer(migrated: str, admin: Any) -> Customer:  # noqa: ANN401, F811
    return new_customer(admin)


def claims(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    return dict(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))))


def caller(tokens: dict[str, str]) -> Any:  # noqa: ANN401 - access_tokens.Caller
    """Whom the API takes the bearer for."""

    async def verify() -> Any:  # noqa: ANN401
        async with httpx.AsyncClient(timeout=10) as http:
            verifier = AccessTokenVerifier(issuer=support.ISSUER, audience="horizon-api", http=http)
            return await verifier.verify(f"Bearer {tokens['access_token']}")

    return asyncio.run(verify())


def roles(customer: Customer, user: Any) -> set[str]:  # noqa: ANN401
    result = customer.sign_in(user)
    assert result.tokens is not None, result.page
    return set(caller(result.tokens).roles)


@pytest.mark.parametrize("provider", [Provider.ENTRA, Provider.SAML])
def test_a_tenant_signs_in_through_its_own_provider(customer: Customer, provider: Provider) -> None:
    assert customer.connect(provider) == (SsoStatus.DONE, None)

    person = customer.person()
    first, later = customer.sign_in(person), customer.sign_in(person)

    for result in (first, later):
        assert result.tokens is not None, result.page
        found = caller(result.tokens)
        assert (found.tenant, found.roles) == (customer.context, frozenset())
        assert claims(result.tokens["access_token"])["idp"] == customer.tenant.slug
    [account] = customer.accounts(person.email)
    assert customer.keycloak.get(f"/users/{account['id']}/credentials") == []


@pytest.mark.parametrize("provider", [Provider.ENTRA, Provider.SAML])
def test_groups_decide_every_role_at_every_sign_in(customer: Customer, provider: Provider) -> None:
    pairs = [(PLANNERS, "demand-planner"), (PLANNERS, "viewer"), (VIEWERS, "viewer")]
    assert customer.connect(provider, *pairs) == (SsoStatus.DONE, None)
    person = customer.person(PLANNERS, "unmapped")

    assert roles(customer, person) == {"demand-planner", "viewer"}
    customer.keycloak.set_customer_groups(person, VIEWERS)
    assert roles(customer, person) == {"viewer"}
    [account] = customer.accounts(person.email)
    given = customer.keycloak.client("horizon-api")["id"]
    admin_role = customer.keycloak.get(f"/clients/{given}/roles/tenant-admin")
    customer.keycloak.post(f"/users/{account['id']}/role-mappings/clients/{given}", [admin_role])  # in the console
    assert roles(customer, person) == {"viewer"}
    customer.keycloak.set_customer_groups(person)
    assert roles(customer, person) == set()


@pytest.mark.parametrize("provider", [Provider.ENTRA, Provider.SAML])
def test_a_role_whose_pair_was_removed_goes_away_and_the_change_signs_people_out(
    customer: Customer, provider: Provider
) -> None:
    customer.connect(provider, (PLANNERS, "tenant-admin"), (PLANNERS, "viewer"))
    person = customer.person(PLANNERS)
    before = customer.sign_in(person)
    assert caller(before.tokens).roles == {"tenant-admin", "viewer"}

    assert customer.connect(provider, (PLANNERS, "viewer")) == (SsoStatus.DONE, None)

    assert refresh(before.tokens).status_code == 400
    assert roles(customer, person) == {"viewer"}


def test_a_provider_signs_in_only_addresses_of_its_tenants_domains(customer: Customer) -> None:
    customer.connect()
    second = f"{secrets.token_hex(5)}.example.test"
    assert customer.prove(second) == ("proven", None)
    other = f"{secrets.token_hex(4)}.example.test"

    assert customer.sign_in(customer.person(email=f"a@{second}")).tokens is not None
    for email in (f"a@{other}", f"b@sub.{customer.domain}", f"c@{customer.domain}.{other}"):
        person = customer.person(email=email)
        assert customer.sign_in(person).tokens is None, email
        assert customer.accounts(email) == [], email  # not even an account that holds the address


def test_a_provider_that_sends_no_address_signs_nobody_in(customer: Customer) -> None:
    customer.connect()
    person = customer.person(email=f"{secrets.token_hex(4)}@{customer.domain}")
    customer.keycloak.set_customer_user(person, email="")
    assert customer.sign_in(person).tokens is None


def test_google_is_held_to_the_workspace_domain(customer: Customer) -> None:
    """A consumer account of Google can have a company's address, but no `hd`."""
    customer.connect(Provider.GOOGLE)
    consumer = customer.person()
    workspace = customer.person(attributes={"hd": [customer.domain]})
    foreign = customer.person(attributes={"hd": ["elsewhere.example.test"]})

    assert customer.sign_in(consumer).tokens is None and customer.accounts(consumer.email) == []
    assert customer.sign_in(foreign).tokens is None and customer.accounts(foreign.email) == []
    assert customer.sign_in(workspace).tokens is not None


def test_nobody_types_an_address_that_a_saml_provider_did_not_send(customer: Customer) -> None:
    """Keycloak shows a form when the address is missing. Its field takes nothing from the user."""
    customer.connect(Provider.SAML)
    person = customer.person()
    customer.keycloak.set_customer_user(person, email="")
    typed = f"boss-{secrets.token_hex(4)}@{customer.domain}"
    with support.Browser() as browser:
        first = browser.sign_in(person, parameters={"kc_idp_hint": customer.tenant.slug})
        assert first.tokens is None
        form = support._ANY_FORM_ACTION.search(first.page)
        assert form is not None and 'name="email"' in first.page
        fields = {"email": typed, "username": typed, "firstName": "A", "lastName": "B"}
        browser._send("POST", html.unescape(form.group(1)), data=fields)
    assert customer.accounts(typed) == []


@pytest.mark.parametrize("provider", [Provider.ENTRA, Provider.SAML])
def test_the_people_of_a_removed_domain_are_out(customer: Customer, provider: Provider) -> None:
    second = f"{secrets.token_hex(5)}.example.test"
    customer.prove(second)
    customer.connect(provider)
    stays, leaves = customer.person(), customer.person(email=f"{secrets.token_hex(5)}@{second}")
    kept, ended = customer.sign_in(stays).tokens, customer.sign_in(leaves).tokens
    assert kept is not None and ended is not None

    async def remove(api: UnitOfWork, worker: SsoWorker) -> list[str]:
        found = await requests.read_sso(api, customer.context)
        [domain] = [each for each in found.domains if each.name == second]
        await requests.remove_domain(api, _nothing, customer.context, domain.id, actor=ADMIN)
        await worker.apply(customer.context, actor=SYSTEM)
        return [each.name for each in (await requests.read_sso(api, customer.context)).domains]

    assert customer.run(remove) == [customer.domain]
    assert (refresh(kept).status_code, refresh(ended).status_code) == (200, 400)
    assert customer.sign_in(stays).tokens is not None and customer.sign_in(leaves).tokens is None


@pytest.mark.parametrize("provider", [Provider.ENTRA, Provider.SAML])
def test_without_the_last_pair_the_roles_of_groups_are_gone(customer: Customer, provider: Provider) -> None:
    customer.connect(provider, (PLANNERS, "tenant-admin"))
    person = customer.person(PLANNERS)
    assert roles(customer, person) == {"tenant-admin"}
    assert customer.connect(provider) == (SsoStatus.DONE, None)
    assert roles(customer, person) == set()


def test_an_account_outside_the_domains_opens_nothing_and_is_deleted(
    customer: Customer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SAML has no filter in Keycloak: the account is made, but it is in no organization."""
    customer.connect(Provider.SAML, (PLANNERS, "tenant-admin"))
    member = customer.person(PLANNERS)
    outside = customer.person(PLANNERS, email=f"{secrets.token_hex(5)}@elsewhere.example.test")
    assert customer.sign_in(member).tokens is not None
    made = customer.sign_in(outside)
    assert made.tokens is not None
    with pytest.raises(Unauthenticated):
        caller(made.tokens)
    [account] = customer.accounts(outside.email)

    async def clean(_api: UnitOfWork, worker: SsoWorker) -> int:
        return await delete_outsiders(worker.unit_of_work, customer.context, actor=SYSTEM, directory=worker.directory)

    assert customer.run(clean) == 0  # it may be a first sign-in that is still going on
    monkeypatch.setattr(sso_outsiders, "SETTLED", timedelta(seconds=-60))
    assert customer.run(clean) == 1

    assert customer.accounts(outside.email) == [] and len(customer.accounts(member.email)) == 1
    [event] = [each for each in events(customer.tenant.id) if each.action == "sso.account_deleted"]
    assert event.target_id == account["id"]


def test_a_saml_answer_signed_with_another_key_is_refused(customer: Customer) -> None:
    stranger = certificate_of(customer.keycloak.certificate(of_customer=False))
    assert customer.connect(Provider.SAML, certificates=(stranger,)) == (SsoStatus.DONE, None)
    person = customer.person()
    assert customer.sign_in(person).tokens is None and customer.accounts(person.email) == []

    both = (stranger, certificate_of(customer.keycloak.certificate()))  # while one replaces the other
    assert customer.connect(Provider.SAML, certificates=both) == (SsoStatus.DONE, None)
    assert customer.sign_in(person).tokens is not None


def test_a_provider_never_signs_in_to_another_tenant(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    acme, globex = new_customer(admin), new_customer(admin)
    acme.connect(Provider.SAML, (PLANNERS, "tenant-admin"))
    globex.connect()
    local = admin.user(globex.organization_id, tenant_id=globex.tenant.id, roles=("viewer",))

    # Acme's provider asserts the address of a Globex user, and of one who has not signed in yet.
    for email in (local.email, f"{secrets.token_hex(5)}@{globex.domain}"):
        result = acme.sign_in(acme.person(PLANNERS, email=email))
        if result.tokens is not None:
            with pytest.raises(Unauthenticated):
                caller(result.tokens)
    assert admin.get(f"/users/{local.id}/federated-identity") == []


def test_a_link_to_another_tenants_provider_opens_nothing(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    """Only Keycloak's console can make such a link. Keycloak then signs the user in, and the API refuses the token."""
    acme, globex = new_customer(admin), new_customer(admin)
    acme.connect()
    local = admin.user(globex.organization_id, tenant_id=globex.tenant.id, roles=("tenant-admin",))
    stranger = acme.person()
    link = {"identityProvider": acme.tenant.slug, "userId": stranger.id, "userName": stranger.username}
    admin.post(f"/users/{local.id}/federated-identity/{acme.tenant.slug}", link)

    result = acme.sign_in(stranger)

    assert result.tokens is not None, result.page
    found = claims(result.tokens["access_token"])
    assert (found["sub"], list(found["tenant_organizations"])) == (local.id, [globex.tenant.slug])
    with pytest.raises(Unauthenticated):
        caller(result.tokens)


def test_a_domain_belongs_to_one_tenant(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    acme, globex = new_customer(admin), new_customer(admin)
    assert globex.prove(acme.domain) == ("pending", "sso_domain_taken")


def test_a_connection_needs_an_admin_with_a_horizon_account(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    customer = new_customer(admin)
    [local] = admin.get(f"/organizations/{customer.organization_id}/members")
    admin._http.put(f"/users/{local['id']}", json={"enabled": False}).raise_for_status()
    assert customer.connect() == (SsoStatus.FAILED, "sso_needs_local_admin")
    assert admin.get(f"/identity-provider/instances/{customer.tenant.slug}") is None

    admin._http.put(f"/users/{local['id']}", json={"enabled": True}).raise_for_status()
    customer.connect(Provider.ENTRA, (PLANNERS, "tenant-admin"))
    assert roles(customer, customer.person(PLANNERS)) == {"tenant-admin"}

    async def demote(_api: UnitOfWork, worker: SsoWorker) -> None:
        await tenancy.set_member_roles(
            worker.unit_of_work,
            customer.context,
            user_id=UUID(local["id"]),
            roles=frozenset({"viewer"}),
            actor=SYSTEM,
            directory=worker.directory,
        )

    with pytest.raises(tenancy.LastTenantAdmin):  # the provider's admin does not count
        customer.run(demote)


def test_a_connection_that_is_switched_off_signs_everybody_out(customer: Customer) -> None:
    customer.connect()
    person = customer.person()
    tokens = customer.sign_in(person).tokens
    assert customer.connect(enabled=False) == (SsoStatus.DONE, None)
    assert refresh(tokens).status_code == 400
    assert customer.sign_in(person).tokens is None
    customer.connect()
    assert customer.sign_in(person).tokens is not None  # the same account


def test_the_provider_cannot_change_once_somebody_came_through_it(customer: Customer) -> None:
    customer.connect()
    assert customer.connect(Provider.SAML) == (SsoStatus.DONE, None)  # nobody did yet
    person = customer.person()
    assert customer.sign_in(person).tokens is not None
    assert customer.connect() == (SsoStatus.FAILED, "sso_provider_fixed")
    assert customer.sign_in(person).tokens is not None


def test_a_change_without_a_secret_keeps_the_one_keycloak_has(customer: Customer) -> None:
    customer.connect()

    async def change(api: UnitOfWork, worker: SsoWorker) -> None:
        settings = (await requests.read_sso(api, customer.context)).connection
        assert settings is not None
        await requests.request_connection(
            api,
            worker.keys,
            _nothing,
            customer.context,
            settings=settings.settings,
            pairs=(GroupRole(VIEWERS, "viewer"),),
            enabled=True,
            secret=None,
            secret_ends_on=datetime.now(UTC).date(),
            expected=ANY,
            actor=ADMIN,
        )
        await worker.apply(customer.context, actor=SYSTEM)

    customer.run(change)
    assert customer.prove(f"{secrets.token_hex(5)}.example.test") == ("proven", None)  # which writes it again
    assert roles(customer, customer.person(VIEWERS)) == {"viewer"}
