"""Whether an address is of the tenant's own people (issue #145): then its owner comes in as a member, whose access the
company's directory and admins can end, and never as somebody from outside."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.tenancy.domain.sso import DomainState
from horizon.modules.tenancy.infrastructure import members_table, sso_table


async def is_company_address(connection: AsyncConnection, email: str) -> bool:
    """A member's address, or one in a domain that the tenant proved for its sign-in. `email` is in its normal form."""
    if await members_table.member_of_email(connection, email) is not None:
        return True
    domain = email.rpartition("@")[2]
    return any(
        each.name == domain and each.state is DomainState.PROVEN for each in await sso_table.all_domains(connection)
    )
