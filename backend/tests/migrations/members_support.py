"""An identity provider in memory, for tests of the identity worker that need no Keycloak (issue #77)."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from uuid import UUID

from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.organizations import Account
from horizon.modules.tenancy.application.sso_outsiders import FederatedAccount
from horizon.modules.tenancy.domain.errors import InvitationNotPossible, SsoDomainTaken
from horizon.modules.tenancy.domain.sso import ROLE_MAPPER, Federation


@dataclass
class User:
    id: UUID
    email: str
    locale: str = "pt-BR"
    enabled: bool = True
    federated: bool = False
    providers: set[str] = field(default_factory=set)  # the aliases of the ones a federated user comes through
    roles: set[str] = field(default_factory=set)
    organizations: set[str] = field(default_factory=set)
    sessions_ended: int = 0
    links: int = 0  # access links mailed
    password: bool = False
    created_at: datetime = datetime(2026, 1, 1, tzinfo=UTC)


class InMemoryDirectory:
    """Tenants with an organization each, and their users. `fail` names calls that fail, once each."""

    def __init__(self, *tenants: UUID) -> None:
        self.organizations = {tenant: tenancy.Organization(f"kc-{tenant}", f"t-{tenant}", tenant) for tenant in tenants}
        self.users: dict[UUID, User] = {}
        self.fail: list[str] = []
        self.pauses: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self.domains: dict[str, frozenset[str]] = {}  # by organization
        self.federations: dict[str, Federation] = {}  # tenants' own providers, by alias

    def user(self, email: str, *tenants: UUID, **values: object) -> User:
        user = User(uuid.uuid4(), email, organizations={f"kc-{each}" for each in tenants}, **values)  # type: ignore[arg-type]
        self.users[user.id] = user
        return user

    def of(self, email: str) -> User:
        return next(user for user in self.users.values() if user.email == email)

    def pause(self, name: str) -> tuple[asyncio.Event, asyncio.Event]:
        """Hold the next call of this name: the event it sets once it is reached, and the one that lets it go on."""
        self.pauses[name] = asyncio.Event(), asyncio.Event()
        return self.pauses[name]

    async def _pause(self, name: str) -> None:
        if name in self.pauses:
            reached, go_on = self.pauses.pop(name)
            reached.set()
            await go_on.wait()

    def _call(self, name: str) -> None:
        if name in self.fail:
            self.fail.remove(name)
            raise tenancy.IdentityProviderUnavailable(f"{name} failed")

    def _user(self, user_id: UUID) -> User:
        if user_id not in self.users:
            raise tenancy.UserNotFound("no such user")
        return self.users[user_id]

    async def organization_of_tenant(self, tenant_id: UUID) -> tenancy.Organization | None:
        self._call("organization_of_tenant")
        return self.organizations.get(tenant_id)

    async def organizations_of(self, user_id: UUID) -> list[tenancy.Organization]:
        self._call("organizations_of")
        await self._pause("organizations_of")
        held = self._user(user_id).organizations
        return [each for each in self.organizations.values() if each.id in held]

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        self._call("roles_of")
        return frozenset(self._user(user_id).roles)

    async def grant_roles(self, user_id: UUID, roles: frozenset[str]) -> None:
        self._call("grant_roles")
        await self._pause("grant_roles")
        self._user(user_id).roles |= roles

    async def revoke_roles(self, user_id: UUID, roles: frozenset[str]) -> None:
        self._call("revoke_roles")
        await self._pause("revoke_roles")
        self._user(user_id).roles -= roles

    async def end_sessions(self, user_id: UUID) -> None:
        self._call("end_sessions")
        self._user(user_id).sessions_ended += 1

    async def disable_user(self, user_id: UUID) -> None:
        self._call("disable_user")
        await self._pause("disable_user")
        self._user(user_id).enabled = False

    async def enable_user(self, user_id: UUID) -> None:
        self._call("enable_user")
        self._user(user_id).enabled = True

    async def remove_member(self, organization_id: str, user_id: UUID) -> bool:
        await self._pause("remove_member")
        user = self._user(user_id)
        if organization_id not in user.organizations:
            return False
        if user.federated:
            raise tenancy.ManagedMember("the member came through the tenant's identity provider")
        user.organizations.remove(organization_id)
        return True

    async def find_account(self, email: str) -> Account | None:
        self._call("find_account")
        found = [Account(user.id, user.email, user.enabled) for user in self.users.values() if user.email == email]
        return found[0] if found else None

    async def get_account(self, user_id: UUID) -> Account:
        self._call("get_account")
        user = self._user(user_id)
        return Account(user.id, user.email, user.enabled)

    async def create_account(self, email: str, locale: str) -> UUID:
        if email.startswith("refused"):
            raise InvitationNotPossible("the identity provider does not take this address")
        return self.user(email, locale=locale).id

    async def set_locale(self, user_id: UUID, locale: str) -> None:
        self._user(user_id).locale = locale

    async def providers_of(self, user_id: UUID) -> frozenset[str]:
        return frozenset(self._user(user_id).providers)

    async def delete_account(self, user_id: UUID) -> None:
        self.users.pop(user_id, None)

    async def is_federated(self, user_id: UUID) -> bool:
        return self._user(user_id).federated

    async def add_member(self, organization_id: str, user_id: UUID) -> None:
        self._call("add_member")
        self._user(user_id).organizations.add(organization_id)

    async def mail_access_link(self, user_id: UUID) -> None:
        self._call("mail_access_link")
        self._user(user_id).links += 1

    async def count_members(self, organization_id: str) -> int:
        self._call("count_members")
        return sum(organization_id in user.organizations for user in self.users.values())

    async def members_of(self, organization_id: str) -> list[Account]:
        self._call("members_of")
        found = [
            Account(user.id, user.email, user.enabled)
            for user in self.users.values()
            if organization_id in user.organizations
        ]
        await self._pause("members_of")
        return found

    # ---- tenants' own providers (issue #37) ---------------------------------------------------------------- #

    entity_id = "https://sso.example.test/realms/horizon"

    async def set_domains(self, organization_id: str, names: frozenset[str]) -> None:
        self._call("set_domains")
        if any(names & held for owner, held in self.domains.items() if owner != organization_id):
            raise SsoDomainTaken("another organization has the domain")
        self.domains[organization_id] = names

    async def federation_source(self, alias: str) -> tuple[str, ...] | None:
        found = self.federations.get(alias)
        return None if found is None else found.source

    async def has_role_rules(self, alias: str) -> bool:
        return alias in self.federations and any(
            each.name.startswith(ROLE_MAPPER) for each in self.federations[alias].mappers
        )

    async def switch_off(self, alias: str) -> None:
        if alias in self.federations:
            self.federations[alias] = replace(self.federations[alias], enabled=False)

    async def put_federation(self, organization_id: str, wanted: Federation) -> None:
        self._call("put_federation")
        self.federations[wanted.alias] = wanted

    async def has_credentials(self, user_id: UUID) -> bool:
        return self._user(user_id).password

    async def limit_to(self, alias: str, names: frozenset[str]) -> None:
        await self._pause("limit_to")
        if alias in self.federations and not names:
            self.federations[alias] = replace(self.federations[alias], enabled=False)

    async def came_through(self, alias: str, *, at_most: int | None = None) -> list[FederatedAccount]:
        found = [
            FederatedAccount(each.id, each.email, each.created_at)
            for each in self.users.values()
            if alias in each.providers
        ]
        return found[:at_most]
