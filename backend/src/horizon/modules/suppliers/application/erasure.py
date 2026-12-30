"""The accounts of suppliers' people when a tenant is erased (issue #145, ADR-0028): those whom no other tenant has let
in go, the others stay. A store of `erase_tenant`, erased before PostgreSQL, whose rows say who they are."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.suppliers.application.accounts import SupplierAccounts, forget, lock_address
from horizon.modules.suppliers.infrastructure import tables
from horizon.modules.tenancy.api import ErasureRefused

_NO_CLIENT = "people of suppliers have accounts, and the client that deletes them is not configured"


class SupplierAccountStore:
    name = "supplier_accounts"

    def __init__(self, unit_of_work: UnitOfWork, context: TenantContext, accounts: SupplierAccounts | None) -> None:
        self._unit_of_work = unit_of_work
        self._context = context
        self._accounts = accounts  # None: the environment has no realm of suppliers

    async def refusals(self) -> Sequence[str]:
        """Without a client there may be invitations that no worker has seen to, and no account."""
        if self._accounts is None and any(person_id is not None for _, person_id, _ in await self._people()):
            return [_NO_CLIENT]
        return []

    async def traces(self) -> Sequence[str]:
        return []

    async def forget(self) -> None:
        """Nothing names the tenant in the realm of suppliers."""

    async def held(self) -> Mapping[str, int]:
        return {"people": len(await self._people())}

    async def erase(self, before_each: Callable[[], Awaitable[None]]) -> int:
        """End each access, which takes the person out of the directory, and then the account that nobody else has."""
        if refusals := await self.refusals():  # also when the erasure goes on: nobody would find the accounts later
            raise ErasureRefused(refusals[0])
        found = await self._people()
        for id_, person_id, email in found:
            await before_each()
            async with self._unit_of_work.transaction(self._context) as connection:
                await lock_address(connection, email)  # before the row, as the identity worker does
                await tables.end_person(connection, id_, None)
                if self._accounts is None:
                    await tables.forget_address(connection, id_)
                else:
                    await forget(connection, id_, person_id, email, self._accounts)
        return len(found)

    async def _people(self) -> list[tuple[UUID, str | None, str]]:
        """Those whose access goes on, or whose end still waits to be seen to."""
        async with self._unit_of_work.transaction(self._context) as connection:
            return await tables.people_left(connection)
