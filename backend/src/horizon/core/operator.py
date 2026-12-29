"""The tenant context of an operator command, the fourth place that makes one (08-multi-tenancy-and-security §4.1,
ADR-0021).

An operator command acts for a tenant the operator names: removing a member of it, or recording in its audit log
that one of its users was deactivated. It runs as a one-off operator job with the database and identity provider
credentials of the platform's operators (`horizon.entrypoints.admin`), never in an api or worker pod. No credential
of the tenant verifies the id; the operator's own access does, and every change the command makes is audited with
an operator actor.

The internal admin console (`horizon_console`, ADR-0031) makes the context of the tenant that a request names the same
way, once the token of a platform admin is verified (`horizon_console.identity`).

The provisioner (`horizon.entrypoints.provisioner`, ADR-0031) makes the context of the tenant that it has just created
for a request, or that an earlier request made.

Only `horizon.entrypoints.admin`, `horizon_console.identity` and `horizon.entrypoints.provisioner` may import this
module: the import-linter contract `operator-context-guarded` enforces it for static imports under `src`.
"""

from __future__ import annotations

from uuid import UUID

from horizon.core.tenancy import TenantContext


def operator_context(tenant_id: UUID) -> TenantContext:
    """The context of a tenant that an operator command, a platform admin or the provisioner acts for."""
    return TenantContext(tenant_id)
