"""A tenant with suppliers, through the customer's API, the identity worker's code and the portal's (issue #145). The
accounts are in memory here; `tests/portal/test_supplier_keycloak.py` has the realm."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
from console_support import work_as
from supplier_attacks import Connect, Work
from test_ingestion import new_tenant
from test_me import signed_in
from test_user_locale import with_api

from horizon.core.db_roles import API, IDENTITY, SUPPLIER
from horizon.core.http.pagination import PageParams
from horizon.core.schedules import run_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints.scheduler import WHILE_CLOSED, starters
from horizon.modules.audit import api as audit
from horizon.modules.suppliers import api as suppliers
from horizon.modules.suppliers.application.accounts import see_to_people
from horizon.modules.tenancy.api import Account, IdentityProviderUnavailable, InvitationNotPossible

SYSTEM = audit.Actor.system("t-synthetic:supplier-access:all")


@dataclass
class InMemoryAccounts:
    """The realm of suppliers' people."""

    by_email: dict[str, UUID] = field(default_factory=dict)
    mailed: list[UUID] = field(default_factory=list)
    refused: set[str] = field(default_factory=set)
    unmailable: set[str] = field(default_factory=set)
    locked: set[str] = field(default_factory=set)  # disabled, as while an operator deletes them
    down: bool = False

    async def find_account(self, email: str) -> Account | None:
        self._answers()
        id_ = self.by_email.get(email)
        return None if id_ is None else Account(id_, email, email not in self.locked)

    async def create_account(self, email: str, locale: str) -> UUID:
        self._answers()
        if email in self.refused:
            raise InvitationNotPossible("not an address")
        self.by_email[email] = uuid4()
        return self.by_email[email]

    async def mail_access_link(self, user_id: UUID) -> None:
        self._answers()
        if user_id in {self.by_email.get(email) for email in self.unmailable}:
            raise IdentityProviderUnavailable("the mail server refused the address")
        self.mailed.append(user_id)

    async def delete_account(self, user_id: UUID) -> None:
        self._answers()
        self.locked -= {email for email, id_ in self.by_email.items() if id_ == user_id}
        self.by_email = {email: id_ for email, id_ in self.by_email.items() if id_ != user_id}

    def _answers(self) -> None:
        if self.down:
            raise IdentityProviderUnavailable("the identity provider does not answer")


@dataclass
class Company:
    """A tenant as its people use it."""

    http: httpx.AsyncClient
    context: TenantContext
    accounts: InMemoryAccounts
    sql: Work

    async def ask(self, method: str, path: str, body: object = None, *roles: str, **headers: str) -> httpx.Response:
        me = signed_in(self.context, "user-ana", "Ana", *(roles or ("tenant-admin", "supply-planner")))
        return await self.http.request(method, f"/v1{path}", json=body, headers=me | headers)

    async def supplier(self, code: str = "S-1", name: str = "Synthetic supplier") -> str:
        made = await self.ask("POST", "/suppliers", {"code": code, "name": name})
        assert made.status_code == 201, made.text
        return str(made.json()["id"])

    async def invite(self, supplier: str, email: str, locale: str = "pt-BR") -> httpx.Response:
        return await self.ask("POST", f"/suppliers/{supplier}/people", {"email": email, "locale": locale})

    async def invited(self, supplier: str, email: str) -> tuple[str, str]:
        """The id of the access and the account, once the identity worker is done."""
        answer = await self.invite(supplier, email)
        assert answer.status_code == 202, answer.text
        await self.work()
        return str(answer.json()["id"]), str(self.accounts.by_email[email])

    async def joined(self, supplier: str, email: str) -> tuple[str, str]:
        access, person = await self.invited(supplier, email)
        assert await self.accept(person)
        return access, person

    async def people(self, supplier: str) -> dict[str | None, str]:
        """The state of each, by address."""
        found = (await self.ask("GET", f"/suppliers/{supplier}/people")).json()["items"]
        return {each["email"]: each["state"] for each in found}

    async def work(self) -> bool:
        """What the activity of the identity worker does."""
        async with work_as(IDENTITY) as work:
            return await see_to_people(work, self.context, accounts=self.accounts, actor=SYSTEM)

    async def rest(self) -> None:
        """The time after which a step that did not work is tried again."""
        await self.sql.admin("UPDATE suppliers.people SET tried_at = NULL WHERE tried_at IS NOT NULL")

    async def tick(self) -> None:
        """The scheduler, as it registers its work, with nothing left that needs a workflow."""
        async with work_as(API) as work:
            kinds = starters(work, cast(Any, None), cast(Any, None))
            only = {suppliers.ACCESS_KIND: kinds[suppliers.ACCESS_KIND]}
            assert (await run_due(work.engine, only, while_closed=WHILE_CLOSED)).failed == 0

    async def accept(self, person: str) -> bool:
        async with portal() as work:
            return await suppliers.portal.accept(work, self.context, person)

    async def reads(self, person: str) -> list[suppliers.SentCopy]:
        async with portal() as work:
            return await suppliers.portal.copies(work, self.context, person)

    async def log(self, target: str) -> list[str]:
        """The actions on a target, the oldest first."""
        async with work_as(API) as work:
            filter_ = audit.EventFilter(target_id=target)
            events, _ = await audit.list_events(work, self.context, filter_, PageParams(limit=100, cursor=None))
        return [event.action for event in events[::-1]]


@asynccontextmanager
async def portal() -> AsyncIterator[UnitOfWork]:
    async with work_as(SUPPLIER) as work:
        yield work


async def customers(person: str) -> dict[str, bool]:
    """Who let the person in, by name, and whether the person accepted."""
    async with portal() as work:
        return {each.customer: each.accepted for each in await suppliers.portal.customers(work, person)}


def with_companies(
    migrated: str,
    connect: Connect,
    tenants: list[TenantContext],
    scenario: Callable[[Company, Company], Awaitable[None]],
) -> None:
    async def run(http: httpx.AsyncClient) -> None:
        accounts, sql = InMemoryAccounts(), Work(connect, migrated)
        both = [Company(http, await new_tenant(tenants, slug), accounts, sql) for slug in ("acme", "globex")]
        await scenario(*both)

    with_api(run)


def refused(answer: httpx.Response, status: int, code: str) -> None:
    assert (answer.status_code, answer.json()["code"]) == (status, code), answer.text
