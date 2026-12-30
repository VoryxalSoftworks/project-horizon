"""The accounts of suppliers' people for a data subject request (ADR-0027, ADR-0036): a realm of their own, without
organizations or roles. Which tenants there are, the customers' realm says."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from horizon.modules.tenancy.application.organizations import Account, Organization
from horizon.modules.tenancy.domain.data_subjects import Correction
from horizon.modules.tenancy.infrastructure.keycloak_organizations import KeycloakOrganizations


@dataclass(frozen=True, slots=True)
class SupplierSubjects:
    """A `SubjectDirectory`."""

    accounts: KeycloakOrganizations  # of the suppliers' realm
    customers: KeycloakOrganizations

    async def tenant_organizations(self) -> Sequence[Organization]:
        return await self.customers.tenant_organizations()

    async def organizations_of(self, user_id: UUID) -> list[Organization]:
        await self.accounts.get_account(user_id)  # raises UserNotFound, as for anybody
        return []

    async def roles_of(self, user_id: UUID) -> frozenset[str]:
        return frozenset()

    async def members_of(self, organization_id: str) -> list[Account]:
        return await self.customers.members_of(organization_id)

    async def get_account(self, user_id: UUID) -> Account:
        return await self.accounts.get_account(user_id)

    async def find_account(self, email: str) -> Account | None:
        return await self.accounts.find_account(email)

    async def account_data(self, user_id: UUID) -> Mapping[str, object]:
        return await self.accounts.account_data(user_id)

    async def is_federated(self, user_id: UUID) -> bool:
        await self.accounts.get_account(user_id)
        return False  # the realm has no identity provider

    async def correct_account(self, user_id: UUID, correction: Correction) -> None:
        await self.accounts.correct_account(user_id, correction)

    async def disable_user(self, user_id: UUID) -> None:
        await self.accounts.disable_user(user_id)

    async def end_sessions(self, user_id: UUID) -> None:
        await self.accounts.end_sessions(user_id)

    async def delete_account(self, user_id: UUID) -> None:
        await self.accounts.delete_account(user_id)
