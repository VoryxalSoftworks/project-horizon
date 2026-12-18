"""Resetting the second factor of a local account that lost it (08-multi-tenancy-and-security §2).

Every local account gives a WebAuthn key or OTP at each sign-in, and one with neither sets up OTP at its next
sign-in. A user who lost theirs is reset by an operator, after confirming who is asking by a channel other than the
account (the runbook in infra/keycloak/README.md): their OTP, WebAuthn and recovery-code credentials are deleted,
their sessions end, and `user.second_factor_reset` is recorded in each tenant they are a member of, with the number of
credentials deleted. The password stays: the user signs in with it and enrols again at once.

The identity provider is changed first, then the audit log, as in `revocation`. The call is idempotent: one that
failed in between is completed by the same call again, which deletes nothing more and records the events again. A
federated user (linked to a tenant's identity provider) is refused: their second factor is that provider's.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.organizations import Organization
from horizon.modules.tenancy.domain.errors import FederatedUser


@dataclass(frozen=True)
class SecondFactorReset:
    credentials: int  # deleted by this call: a retry after a partial failure counts only what was left
    tenants: list[UUID]  # whose audit logs record it; none for a user of no tenant


class SecondFactorDirectory(Protocol):
    """The identity provider's users and credentials, as a reset needs them."""

    async def organizations_of(self, user_id: UUID) -> list[Organization]:
        """The organizations the user is a member of. Raises `UserNotFound`."""
        ...

    async def is_federated(self, user_id: UUID) -> bool:
        """Whether the user is linked to an identity provider. Raises `UserNotFound`."""
        ...

    async def remove_second_factors(self, user_id: UUID) -> int:
        """Delete the user's OTP, WebAuthn and recovery-code credentials; how many. Raises `UserNotFound`."""
        ...

    async def end_sessions(self, user_id: UUID) -> None:
        """End every session of the user, which revokes its refresh tokens. Raises `UserNotFound`."""
        ...


async def reset_second_factor(
    unit_of_work: UnitOfWork,
    *,
    user_id: UUID,
    actor: Actor,
    directory: SecondFactorDirectory,
    contexts: Callable[[UUID], TenantContext],
) -> SecondFactorReset:
    """Delete the user's second factors, end their sessions and record `user.second_factor_reset` in each tenant they
    are a member of. What was deleted and audited. `contexts` makes the context of each tenant:
    `horizon.core.operator.operator_context` for an operator command. Raises `UserNotFound`, `FederatedUser` or
    `IdentityProviderUnavailable`."""
    tenants = sorted({each.tenant_id for each in await directory.organizations_of(user_id) if each.tenant_id})
    if await directory.is_federated(user_id):
        raise FederatedUser(
            "the user is linked to a tenant's identity provider, which resets their second factor; "
            "for an account that also signs in locally, remove the link first"
        )
    removed = await directory.remove_second_factors(user_id)
    await directory.end_sessions(user_id)
    for tenant_id in tenants:
        async with unit_of_work.transaction(contexts(tenant_id)) as connection:
            await record(
                connection,
                tenant_id,
                actor,
                "user.second_factor_reset",
                target=("user", user_id),
                details={"credentials": removed},
            )
    return SecondFactorReset(removed, tenants)
