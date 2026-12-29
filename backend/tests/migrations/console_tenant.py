"""The tenant that a platform admin asked for in the admin console is there, whole (issue #589), for the CI `preview` job
(infra/scripts/preview-workflow.sh). The browser test asked for it and saw it become active; this looks in each store:

- one tenant has the slug, and its log says that a platform admin made it, through a request;
- its organization in Keycloak names it, and no other does;
- its scheduled work waits for the scheduler;
- its two ClickHouse users sign in with the passwords that the runtimes derive, and are bound to it.

Prints the tenant's id alone, for the member who signs in next.

    python tests/migrations/console_tenant.py --slug SLUG > tenant
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from uuid import UUID

import httpx
from sqlalchemy import text

from horizon.core.clickhouse import ClickHouse, TenantIdentities
from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN
from horizon.core.settings import load_settings
from horizon.modules.tenancy import api as tenancy


class CheckFailed(Exception):
    """A store does not have what the provisioner says it made."""


async def in_the_database(slug: str) -> UUID:
    engine = create_database_engine(load_settings(local_database_role=ADMIN))  # it sees every tenant's rows
    try:
        async with engine.connect() as connection:
            found = await connection.execute(
                text("SELECT id FROM tenancy.tenants WHERE slug = :slug AND status = 'active'"), {"slug": slug}
            )
            tenants = list(found.scalars())
            if len(tenants) != 1:
                raise CheckFailed(f"{len(tenants)} active tenants have the slug {slug}")
            made = await connection.execute(
                text(
                    "SELECT array_agg(actor_type::text ORDER BY action) FROM audit.events "
                    "WHERE tenant_id = :tenant AND action IN ('tenant.created', 'tenant.requested')"
                ),
                {"tenant": tenants[0]},
            )
            if (actors := made.scalar_one()) != ["platform_admin"] * 2:
                raise CheckFailed(f"the tenant's log does not say that a platform admin asked for it, but {actors}")
            due = await connection.execute(
                text("SELECT count(*) FROM core.due_work WHERE tenant_id = :tenant"), {"tenant": tenants[0]}
            )
            if due.scalar_one() == 0:
                raise CheckFailed("the tenant has no scheduled work")
            return UUID(str(tenants[0]))
    finally:
        await engine.dispose()


async def in_the_identity_provider(slug: str, tenant: UUID) -> None:
    async with httpx.AsyncClient(timeout=30) as http:
        organization = await tenancy.KeycloakOrganizations.from_settings(load_settings(), http).find(slug)
    if organization is None or organization.tenant_id != tenant:
        raise CheckFailed("Keycloak has no organization of the slug that names the tenant")


async def in_clickhouse(tenant: UUID) -> None:
    settings = load_settings()
    clickhouse, identities = ClickHouse.from_settings(settings), TenantIdentities.from_settings(settings)
    assert clickhouse is not None and identities is not None, "the local stack has both"
    try:
        for user in (await identities.reader(tenant), await identities.batch(tenant)):
            rows = await clickhouse.query(user, "SELECT toString(getSetting('SQL_tenant_id')) AS tenant")
            if rows != [{"tenant": str(tenant)}]:
                raise CheckFailed(f"ClickHouse's user {user.user} is not bound to the tenant")
    finally:
        await clickhouse.aclose()


async def check(slug: str) -> UUID:
    tenant = await in_the_database(slug)
    await in_the_identity_provider(slug, tenant)
    await in_clickhouse(tenant)
    return tenant


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Look in each store for a tenant that the provisioner made.")
    parser.add_argument("--slug", required=True)
    slug = parser.parse_args(argv).slug
    try:
        tenant = asyncio.run(check(slug))
    except Exception as error:  # noqa: BLE001 - whatever it is, the job says which store it was about
        print(f"the tenant {slug} is not whole: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(tenant)
    return 0


if __name__ == "__main__":
    sys.exit(main())
