"""The tenant context of a request to the supplier portal (08-multi-tenancy-and-security §4.1, ADR-0036).

A supplier's person reads for customers that let them in, so the tenant is in the path of the request and not in the
token. The token says who the person is; that the tenant let them in is checked by the database, at every statement
(`suppliers.reading`). The context alone opens nothing: the portal's role reaches no table.

Only `horizon_portal.identity` may import this module: the import-linter contract `portal-context-guarded` enforces it
for static imports under `src`.
"""

from __future__ import annotations

from uuid import UUID

from horizon.core.tenancy import TenantContext


def portal_context(tenant_id: UUID) -> TenantContext:
    """The context of a tenant that a verified person of a supplier names."""
    return TenantContext(tenant_id)
