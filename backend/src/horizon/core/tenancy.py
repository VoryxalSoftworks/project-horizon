"""The tenant context of the work in progress: which tenant this request, job or query acts for.

Only the type, a reader and a binder live here so far. Where a `TenantContext` may be created is decided
with the tenant model (ADR-0016): exactly three places, each from a verified credential. All other code
receives a context and never builds one from a raw id. Creating a tenant binds the new id without
making a context (horizon.core.provisioning), and an operator's command gets the context of the tenants the
operator names (horizon.core.operator_context), both guarded by an import-linter contract
(08-multi-tenancy-and-security §4.1).

Binding a context also tags the active span with `tenant.id`, and the telemetry span processor tags every
span started while it is bound (horizon.core.telemetry), so traces can be filtered per tenant.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

from opentelemetry import trace

TENANT_ID_ATTRIBUTE = "tenant.id"


@dataclass(frozen=True, slots=True)
class TenantContext:
    """The tenant a unit of work acts for.

    Construct it only where ADR-0016 allows (request middleware, ingestion gateway, workers, operator commands
    through `horizon.core.operator_context`) and in tests.
    """

    tenant_id: UUID


_current: ContextVar[TenantContext | None] = ContextVar("tenant_context", default=None)


def current_tenant() -> TenantContext | None:
    """The bound tenant context, or None outside one."""
    return _current.get()


@contextmanager
def use_tenant(context: TenantContext) -> Iterator[TenantContext]:
    """Bind `context` for the duration of the block; restores the previous one afterwards."""
    token = _current.set(context)
    # The span that was already running when the tenant became known (the request's server span).
    trace.get_current_span().set_attribute(TENANT_ID_ATTRIBUTE, str(context.tenant_id))
    try:
        yield context
    finally:
        _current.reset(token)
