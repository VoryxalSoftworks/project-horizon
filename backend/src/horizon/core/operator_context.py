"""The tenant context of a platform operator's command, for tenants the operator names (08 §4.1, ADR-0016).

An operator command runs as a one-off job (`horizon.entrypoints.admin`), never inside a runtime pod, with the
credentials of the job, not of a user. It has no token or grant to read a tenant from: the operator names the
tenants, as `clickhouse-identities` does. The context it gets reaches only what the job's own credentials reach:
the audit commands run as `audit_rt`, which only reads the audit log.

Only `horizon.entrypoints.admin` may import this module: the import-linter contract `tenant-binding-guarded`
enforces it for static imports under `src/horizon`.
"""

from __future__ import annotations

from uuid import UUID

from horizon.core.tenancy import TenantContext


def operator_tenant_context(tenant_id: UUID) -> TenantContext:
    """The context of a tenant an operator named for a command."""
    return TenantContext(tenant_id)
