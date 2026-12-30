"""The accounts of suppliers' people when a tenant is erased (issue #145, ADR-0028): those whom no other tenant has let
in go, the others stay. A store of `erase_tenant`, erased before PostgreSQL, whose rows say who they are."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.suppliers.application.accounts import SupplierAccounts
from horizon.modules.suppliers.infrastructure import tables


class SupplierAccountStore:
    name = "supplier_accounts"

    def __init__(self, unit_of_work: UnitOfWork, context: TenantContext, accounts: SupplierAccounts | None) -> None:
        self._unit_of_work = unit_of_work
        self._context = context
        self._accounts = accounts  # None: the environment has no realm of suppliers

    async def refusals(self) -> Sequence[str]:
        if self._accounts is None and await self._people():
            return ["people of suppliers have accounts, and the client that deletes them is not configured"]
        return []

    async def traces(self) -> Sequence[str]:
        return []

    async def forget(self) -> None:
        """Nothing names the tenant in the realm of suppliers."""

    async def held(self) -> Mapping[str, int]:
        return {"accounts": len(await self._people())}

    async def erase(self, before_each: Callable[[], Awaitable[None]]) -> int:
        """End each access, which takes the person out of the directory, and then the account that nobody else has."""
        found = await self._people()
        for person_id in found:
            await before_each()
            async with self._unit_of_work.transaction(self._context) as connection:
                await tables.end_access_of(connection, person_id)
                if self._accounts is not None and not await tables.has_customers(connection, person_id):
                    await self._accounts.delete_account(UUID(person_id))
        return len(found)

    async def _people(self) -> list[str]:
        """The accounts that still have, or whose end still waits to be seen to."""
        async with self._unit_of_work.transaction(self._context) as connection:
            return await tables.accounts_left(connection)
