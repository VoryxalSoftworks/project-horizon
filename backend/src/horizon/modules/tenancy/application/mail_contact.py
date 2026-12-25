"""Where to write to a member: for the workers that send them mail."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.tenancy.domain.members import MailContact, normal_email
from horizon.modules.tenancy.infrastructure import members_table


async def mail_contact(connection: AsyncConnection, user_id: str) -> MailContact | None:
    """The user's address in the tenant `connection` is bound to. None for a user who is no member any more, is
    disabled, or has no address here: a federated user, whom only the identity provider knows."""
    found = await members_table.contact_of_user(connection, user_id)
    if found is None or found[0] is None:
        return None
    try:
        return MailContact(normal_email(found[0]), found[1])
    except ValueError:  # an operator's import may hold what no mail server takes
        return None
