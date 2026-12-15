"""The process's clients, as route dependencies. The API's lifespan opens them (horizon.entrypoints.api).

A database or lake that is not configured is a deployment fault (500): every environment that serves `/v1`
has both. Temporal may be absent (a preview without workers): routes that start background work then answer
`503 workflows_unavailable`, and every other route still works.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from horizon.core.http.errors import WorkflowsUnavailable, raises
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.unit_of_work import TenantContextMissing, UnitOfWork
from horizon.core.workflows.conventions import TenantWorkflows


@raises(TenantContextMissing)
def _unit_of_work(request: Request) -> UnitOfWork:
    found = getattr(request.app.state, "unit_of_work", None)
    if not isinstance(found, UnitOfWork):
        raise RuntimeError("the API has no database configured")
    return found


def _object_storage(request: Request) -> ObjectStorage:
    found = getattr(request.app.state, "object_storage", None)
    if not isinstance(found, ObjectStorage):
        raise RuntimeError("the API has no object storage configured")
    return found


@raises(WorkflowsUnavailable)
def _tenant_workflows(request: Request) -> TenantWorkflows:
    found = getattr(request.app.state, "tenant_workflows", None)
    if not isinstance(found, TenantWorkflows):
        raise WorkflowsUnavailable("background work cannot be started here")
    return found


Database = Annotated[UnitOfWork, Depends(_unit_of_work)]
Lake = Annotated[ObjectStorage, Depends(_object_storage)]
Workflows = Annotated[TenantWorkflows, Depends(_tenant_workflows)]
