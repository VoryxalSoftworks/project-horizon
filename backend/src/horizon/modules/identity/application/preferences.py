"""Reading and saving what a user chose for themselves in the context's tenant."""

from __future__ import annotations

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.identity.domain.preferences import Locale
from horizon.modules.identity.infrastructure import preferences_table


async def get_locale(unit_of_work: UnitOfWork, context: TenantContext, user_id: str) -> Locale | None:
    """The user's language, None until they chose one."""
    async with unit_of_work.transaction(context) as connection:
        return await preferences_table.read_locale(connection, user_id)


async def set_locale(unit_of_work: UnitOfWork, context: TenantContext, user_id: str, locale: Locale) -> None:
    async with unit_of_work.transaction(context) as connection:
        await preferences_table.save_locale(connection, context.tenant_id, user_id, locale)
