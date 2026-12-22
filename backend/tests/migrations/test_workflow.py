"""The forecasting workflow through the HTTP API against the CI services (#152): a synthetic ERP sales extract goes
through upload, snapshot, forecast run, holdout report and export in under two minutes. The workers of every queue
the workflow uses run in process, as the worker image runs them (horizon.entrypoints.worker).

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, contextmanager
from typing import Any

import httpx
import pytest
from temporalio.worker import Worker
from test_ingestion import grants, new_tenant, runtime
from test_upload_routes import HeaderIdentity
from workflow import STEPS, Target, drive

from horizon.core.db_roles import WORKER
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints import worker as entrypoint
from horizon.entrypoints.api import create_app
from horizon.modules.ingestion import api as ingestion

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

BUDGET_SECONDS = 120  # the acceptance criterion: the whole workflow, workers included
QUEUES = (
    ingestion.INGEST_TASK_QUEUE,
    entrypoint.FORECAST_TASK_QUEUE,
    entrypoint.FORECAST_COMPUTE_QUEUE,
    entrypoint.FORECAST_EXPORT_QUEUE,
)
WRITER = "planning-admin"


@contextmanager
def _threads() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor(max_workers=8) as executor:
        yield executor


def test_the_workflow_runs_through_the_api_in_under_two_minutes(
    migrated: str, sd2: bytes, tenants: list[TenantContext]
) -> None:
    async def scenario() -> tuple[Any, float]:
        acme = await new_tenant(tenants, "acme")
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        client = await connect(load_settings())
        caller = {"x-test-tenant": str(acme.tenant_id), "x-test-roles": WRITER}
        async with AsyncExitStack() as stack:
            work, storage = await stack.enter_async_context(runtime(WORKER))
            await stack.enter_async_context(app.router.lifespan_context(app))  # first: the API's imports are done
            executor = stack.enter_context(_threads())
            resources = entrypoint.Resources(work, storage, "test")  # no ClickHouse: runs publish without loading
            for queue in QUEUES:
                registration = entrypoint.registration_of(queue)
                activities = [*registration.activities]
                for factory in registration.activity_factories:
                    activities.extend(factory(resources))
                worker = Worker(
                    client,
                    task_queue=queue,
                    workflows=list(registration.workflows),
                    activities=activities,
                    activity_executor=executor,
                    interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
                )
                await stack.enter_async_context(worker)
            http = await stack.enter_async_context(
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api", timeout=30)
            )
            started = time.monotonic()
            outcome = await drive(Target(http, caller), sd2)
            return outcome, time.monotonic() - started

    outcome, seconds = asyncio.run(scenario())

    print(f"workflow: {seconds:.1f} s, by step {outcome.seconds}")  # noqa: T201 - read in the CI log
    assert list(outcome.seconds) == list(STEPS)
    assert seconds < BUDGET_SECONDS
    assert outcome.holdout_rows > 0 and outcome.forecast_rows > 0
