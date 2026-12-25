"""Closing a tenant in the local Keycloak (issue #461): its members' sessions end and no new token names it, a user of
another tenant too keeps that one, and reopening restores the organization whole. Run `make up` first."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import httpx
import pytest
from test_access_revocation import ACTOR, admin, new_tenant, operator, refresh, support  # noqa: F401 - `admin` fixture

from horizon.core.db_roles import OFFBOARD
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.errors import Unauthenticated
from horizon.core.operator import operator_context
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy import api as tenancy

pytestmark = pytest.mark.integration


def run(command: Callable[[UnitOfWork, tenancy.KeycloakOrganizations], Awaitable[object]]) -> None:
    async def main() -> None:
        async with operator(OFFBOARD) as (work, directory):
            await command(work, directory)

    asyncio.run(main())


def close(tenant: tenancy.Tenant) -> None:
    run(
        lambda work, directory: tenancy.close_tenant(
            work,
            operator_context(tenant.id),
            slug=tenant.slug,
            reference="REQ-1",
            actor=ACTOR,
            directory=directory,
        )
    )


def reopen(tenant: tenancy.Tenant) -> None:
    run(
        lambda work, directory: tenancy.reopen_tenant(
            work, operator_context(tenant.id), slug=tenant.slug, actor=ACTOR, directory=directory
        )
    )


def tenant_signed_in_to(user: Any) -> UUID | None:  # noqa: ANN401 - keycloak_support's user
    """The tenant the API takes from a new sign-in, or None when there is no token or the API refuses it."""
    tokens = support.browser_login(user).tokens
    if tokens is None:
        return None

    async def verify() -> UUID | None:
        async with httpx.AsyncClient(timeout=5) as http:
            verifier = AccessTokenVerifier(issuer=support.ISSUER, audience="horizon-api", http=http)
            try:
                return (await verifier.verify(f"Bearer {tokens['access_token']}")).tenant.tenant_id
            except Unauthenticated:
                return None

    return asyncio.run(verify())


def test_a_closed_tenant_s_users_are_out_until_it_is_reopened(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    (closed, closed_organization), (kept, kept_organization) = new_tenant(admin), new_tenant(admin)
    member = admin.user(closed_organization, tenant_id=closed.id)
    of_both = admin.user(closed_organization, kept_organization)
    outsider = admin.user(kept_organization, tenant_id=kept.id)
    before = admin.get(f"/organizations/{closed_organization}")
    mine, theirs = support.browser_login(member).tokens, support.browser_login(outsider).tokens
    assert mine is not None and theirs is not None

    close(closed)

    assert refresh(mine).status_code == 400
    assert refresh(theirs).status_code == 200  # another tenant's user notices nothing
    assert tenant_signed_in_to(member) is None
    assert tenant_signed_in_to(of_both) == kept.id

    reopen(closed)

    assert admin.get(f"/organizations/{closed_organization}") == before
    assert tenant_signed_in_to(member) == closed.id
