"""Conventions every workflow follows, applied in one place.

- Every workflow input is a `TenantScoped` dataclass: the tenant travels with the work. Until signed tenant
  grants (#82) replace it, the input carries the tenant id itself; activities never take it from elsewhere.
  That id is an unverified claim, not a `TenantContext` (ADR-0016): no activity opens a tenant-scoped
  database session or storage prefix from it. #82 adds the signed grant that activities verify first.
- Workflow ids name the tenant first, `t-<tenant>:<kind>:<key>`, and the `TenantId` search attribute holds
  it, so a tenant's workflows can be listed and never collide with another tenant's.
- Activities get a start-to-close timeout and the default retry policy unless they have a reason not to.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio.client import Client, WorkflowHandle
from temporalio.common import RetryPolicy, SearchAttributeKey, SearchAttributePair, TypedSearchAttributes

# Must be registered (type Keyword) on every namespace: the Compose dev server registers it at start; sandbox's
# server in #91 and Temporal Cloud's namespaces in #94 must too, or starting a workflow fails.
TENANT_ID = SearchAttributeKey.for_keyword("TenantId")

ACTIVITY_TIMEOUT = timedelta(minutes=5)
# Ten attempts over about four minutes: enough to ride out a database or Temporal failover, bounded so a broken
# dependency fails the workflow instead of retrying forever. Errors that retrying cannot fix are non-retryable.
RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=10,
)

_KIND = re.compile(r"[a-z][a-z0-9-]{0,31}")
_KEY = re.compile(r"[A-Za-z0-9._-]{1,128}")


@dataclass(frozen=True, kw_only=True)
class TenantScoped:
    """Base of every workflow and activity input. `tenant_id` is not a `TenantContext`: see the module notes."""

    tenant_id: str

    def __post_init__(self) -> None:
        try:
            canonical = str(uuid.UUID(self.tenant_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("tenant_id must be a UUID") from None
        if canonical != self.tenant_id:
            raise ValueError("tenant_id must be a lowercase canonical UUID")


def workflow_id(tenant_id: str, kind: str, key: str) -> str:
    if not _KIND.fullmatch(kind):
        raise ValueError("kind: lowercase letters, digits and dashes, starting with a letter")
    if not _KEY.fullmatch(key):
        raise ValueError("key: letters, digits, '.', '_' and '-' only")
    return f"t-{tenant_id}:{kind}:{key}"


async def start_tenant_workflow[Input: TenantScoped, Result](
    client: Client,
    run: Callable[[Any, Input], Awaitable[Result]],
    arg: Input,
    *,
    kind: str,
    key: str,
    task_queue: str,
) -> WorkflowHandle[Any, Result]:
    """Start a workflow with the tenant in its id and search attributes."""
    return await client.start_workflow(
        run,
        arg,
        id=workflow_id(arg.tenant_id, kind, key),
        task_queue=task_queue,
        search_attributes=TypedSearchAttributes([SearchAttributePair(TENANT_ID, arg.tenant_id)]),
    )
