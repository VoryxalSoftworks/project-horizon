"""Having a new tenant's ClickHouse users made (issue #608, ADR-0031).

The provisioner asks (`have_users_made`) with a row of `core.due_work` and waits for the row of
`tenancy.clickhouse_users`, which only the worker writes (`make_users`). Asking opens nothing: the users get the
passwords that the runtimes derive, and the provisioner knows none of them.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from horizon.core.clickhouse import ClickHouse, TenantIdentities, create_tenant_users
from horizon.core.schedules import enrol_due
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_status import tenant_is_active
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.domain.clickhouse_users import LOOK_EVERY, USERS_ITEM, USERS_KIND, WAIT_AT_MOST
from horizon.modules.tenancy.domain.errors import ClickHouseUsersNotMade, TenantNotActive
from horizon.modules.tenancy.infrastructure.clickhouse_users_table import mark_users_made, users_were_made


async def have_users_made(
    unit_of_work: UnitOfWork, context: TenantContext, *, wait: timedelta = WAIT_AT_MOST, every: timedelta = LOOK_EVERY
) -> None:
    """Ask for the tenant's two ClickHouse users and wait until they are made. Safe to repeat: users that are made are
    not asked for again. Raises ClickHouseUsersNotMade after `wait`; what was asked for goes on."""
    async with unit_of_work.transaction(context) as connection:
        if await users_were_made(connection, context.tenant_id):
            return
        await enrol_due(connection, context.tenant_id, USERS_KIND, USERS_ITEM, datetime.now(UTC))
    clock = asyncio.get_running_loop().time
    until = clock() + wait.total_seconds()
    while clock() < until:
        await asyncio.sleep(every.total_seconds())
        async with unit_of_work.transaction(context) as connection:
            if await users_were_made(connection, context.tenant_id):
                return
    raise ClickHouseUsersNotMade(f"no worker made the tenant's ClickHouse users in {wait.total_seconds():.0f} s")


async def make_users(
    unit_of_work: UnitOfWork, clickhouse: ClickHouse, identities: TenantIdentities, context: TenantContext
) -> None:
    """Make the tenant's two ClickHouse users, and say so. A repeat changes nothing. Raises TenantNotActive for a tenant
    that is closed, erased or unknown: it gets none."""
    if not await tenant_is_active(unit_of_work, context):
        raise TenantNotActive("a tenant that is not active gets no ClickHouse users")
    await create_tenant_users(clickhouse, identities, context.tenant_id)
    async with unit_of_work.transaction(context) as connection:
        await mark_users_made(connection, context.tenant_id)
