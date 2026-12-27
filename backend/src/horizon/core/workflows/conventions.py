"""Conventions every workflow follows, applied in one place.

- Every workflow and activity input is a `TenantScoped` dataclass carrying a signed tenant grant
  (horizon.core.grants). `start_tenant_workflow` issues the grant from the starter's `TenantContext` for the
  exact workflow id it starts. Before every activity the worker's interceptor (interceptor.py) verifies it
  and binds the `TenantContext`; activities read `current_tenant()`, never the input's tenant id.
- Workflow ids name the tenant first, `t-<tenant>:<kind>:<key>`, and the `TenantId` search attribute holds
  it, so a tenant's workflows can be listed and never collide with another tenant's. An honest start of an id
  runs once (reject-duplicate policy), except for a workflow that must run one at a time per tenant (the outbox
  dispatcher, `reuse_id`): its fixed id runs again once the previous run has closed, and Temporal refuses a
  second open run. Each start gets a grant of its own and records the run chain it started; the worker holds
  the grant to that chain (runs.py). Continue-as-new keeps the id and the chain, so the grant
  carries over; a child workflow has its own id and so needs its own grant, which only the API can issue: tenant
  workflows start no child workflows yet.
- Activities get a start-to-close timeout and the default retry policy unless they have a reason not to.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from temporalio.client import Client, WorkflowExecutionStatus, WorkflowHandle
from temporalio.common import (
    RetryPolicy,
    SearchAttributeKey,
    SearchAttributePair,
    TypedSearchAttributes,
    WorkflowIDConflictPolicy,
    WorkflowIDReusePolicy,
)
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.grants import DEFAULT_TTL, TenantGrant, TenantGrants
from horizon.core.tenancy import TenantContext

if TYPE_CHECKING:  # workflow modules import this one in the sandbox: keep the database out of it
    from horizon.core.workflows.runs import StartedRuns


@dataclass(frozen=True, slots=True)
class TenantWorkflows:
    """What starts tenant workflows: a client of the Temporal server, the grants that sign each start, and
    the record of the runs started. The API and the ingestion gateway each hold one; only their identities and
    the operator's re-drive job may start workflows (08 §4.1, §4.3)."""

    client: Client
    grants: TenantGrants
    runs: StartedRuns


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

DEFAULT_TASK_QUEUE = "horizon-default"  # the worker's queue without a module of its own

_KIND = re.compile(r"[a-z][a-z0-9-]{0,31}")
_KEY = re.compile(r"[A-Za-z0-9._-]{1,128}")


@dataclass(frozen=True, kw_only=True)
class TenantScoped:
    """Base of every workflow and activity input: the signed grant of the workflow's tenant. Activities pass it
    on unchanged; the interceptor verifies it before each one runs."""

    grant: TenantGrant

    def __post_init__(self) -> None:
        if not isinstance(self.grant, TenantGrant):
            raise TypeError("grant must be a TenantGrant")

    @property
    def tenant_id(self) -> str:
        """The grant's tenant id, for ids and log lines. A claim, not a `TenantContext`: see the module notes."""
        return self.grant.tenant_id


def workflow_id(tenant_id: str, kind: str, key: str) -> str:
    if not _KIND.fullmatch(kind):
        raise ValueError("kind: lowercase letters, digits and dashes, starting with a letter")
    if not _KEY.fullmatch(key):
        raise ValueError("key: letters, digits, '.', '_' and '-' only")
    return f"t-{tenant_id}:{kind}:{key}"


async def is_running(client: Client, workflow: str) -> bool:
    """Whether the workflow id has an open run. A starter that looks often under a fixed id asks first: a start that
    Temporal refuses has already cost a grant, which is a call to the key service."""
    try:
        described = await client.get_workflow_handle(workflow).describe()
    except RPCError as error:
        if error.status == RPCStatusCode.NOT_FOUND:
            return False  # never ran
        raise
    return described.status == WorkflowExecutionStatus.RUNNING


async def start_tenant_workflow[Input: TenantScoped, Result](
    client: Client,
    grants: TenantGrants,
    runs: StartedRuns,
    context: TenantContext,
    run: Callable[[Any, Input], Awaitable[Result]] | str,  # the workflow's run method, or its type name
    build: Callable[[TenantGrant], Input],
    *,
    kind: str,
    key: str,
    task_queue: str,
    ttl: timedelta = DEFAULT_TTL,
    execution_timeout: timedelta | None = None,
    reuse_id: bool = False,
) -> WorkflowHandle[Any, Result]:
    """Start a workflow for `context`'s tenant: its id and search attribute name the tenant, and `build` makes
    the input around a grant issued for that id. `context` must come from a verified credential (ADR-0016).

    `ttl` must cover the whole workflow: activities refuse an expired grant. An id that already ran is refused
    (`WorkflowAlreadyStartedError`), so each start uses a new key. With `reuse_id`, only an id that is running is
    refused: the workflow runs one at a time under a fixed key.

    Before it returns, `runs` records the run's chain for the grant, so a copy of the grant drives no other start.
    A record that fails does not fail the start (runs.py).
    """
    tenant_id = str(context.tenant_id)
    id_ = workflow_id(tenant_id, kind, key)
    arg = build(await grants.issue(context, id_, ttl))
    if arg.grant.workflow_id != id_:
        raise ValueError("build must put the grant it is given in the input")
    handle = await client.start_workflow(
        run,
        arg,
        id=id_,
        task_queue=task_queue,
        search_attributes=TypedSearchAttributes([SearchAttributePair(TENANT_ID, tenant_id)]),
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE if reuse_id else WorkflowIDReusePolicy.REJECT_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
        execution_timeout=execution_timeout,
    )
    await runs.record(context, arg.grant, handle.first_execution_run_id)
    return handle
