"""The process's clients, as route dependencies. The API's lifespan opens them (horizon.entrypoints.api).

A database or lake that is not configured is a deployment fault (500): every environment that serves `/v1`
has both. Temporal may be absent (a preview without workers): routes that start background work then answer
`503 workflows_unavailable`, and every other route still works. So may ClickHouse: routes that read projections
then answer `503 serving_unavailable`.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from horizon.core.clickhouse import Serving
from horizon.core.http.errors import ServingUnavailable, WorkflowsUnavailable
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantWorkflows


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


def _serving(request: Request) -> Serving:
    found = getattr(request.app.state, "serving", None)
    if not isinstance(found, Serving):
        raise ServingUnavailable("projections cannot be read here")
    return found


def _tenant_workflows(request: Request) -> TenantWorkflows:
    found = getattr(request.app.state, "tenant_workflows", None)
    if not isinstance(found, TenantWorkflows):
        raise WorkflowsUnavailable("background work cannot be started here")
    return found


Database = Annotated[UnitOfWork, Depends(_unit_of_work)]
Lake = Annotated[ObjectStorage, Depends(_object_storage)]
Workflows = Annotated[TenantWorkflows, Depends(_tenant_workflows)]
ServingStore = Annotated[Serving, Depends(_serving)]
