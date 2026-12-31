"""A tenant's first forecast run, started for it (a trial's sample data, #49): the scheduler's side.

It is the run a planner gets from the web app's form when they change nothing (`apps/web`, newRun.ts), for weekly
data. Light, as `starter.py`: nothing here imports the `ml` group.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.application.run_requests import check_snapshot, request_run
from horizon.modules.forecasting.domain.errors import RunLimitReached
from horizon.modules.forecasting.domain.run_places import RunCaps, RunPlace
from horizon.modules.forecasting.domain.runs import RunRequest, RunStatus
from horizon.modules.forecasting.infrastructure import runs_table
from horizon.modules.forecasting.workflows.run_input import RUN_KIND
from horizon.modules.forecasting.workflows.starter import start_forecast_run
from horizon.modules.ingestion import api as ingestion

logger = logging.getLogger("horizon.forecasting")

SCOPE = "default"
WEEK = timedelta(weeks=1)
QUARTER = 13  # weeks: forecast ahead, tested at each origin, and between two origins
DECISION_LAG = (5, 13)
ORIGINS = 4
MAX_WINDOW = 260  # weeks of history: five years


class FirstRuns:
    def __init__(
        self, unit_of_work: UnitOfWork, client: Client, grants: TenantGrants, runs: StartedRuns, caps: RunCaps
    ) -> None:
        self._unit_of_work = unit_of_work
        self._client = client
        self._grants = grants
        self._runs = runs
        self._caps = caps

    async def progress(
        self, context: TenantContext, run_id: UUID, now: datetime
    ) -> Literal["absent", "running", "done", "failed"]:
        """How the run is doing: `done` once the scope has a published run, this one or another, and `failed` when this
        one ended without that. A run is `absent` until it was started."""
        async with self._unit_of_work.transaction(context) as connection:
            published = await runs_table.published_run_id(connection, SCOPE)
            run = await runs_table.get_run(connection, run_id)
        if published is not None:
            return "done"
        if run is not None and run.seen_at(now).status in (RunStatus.FAILED, RunStatus.CANCELLED):
            return "failed"
        handle = self._client.get_workflow_handle(workflow_id(str(context.tenant_id), RUN_KIND, str(run_id)))
        try:
            status = (await handle.describe()).status
        except RPCError as error:
            if error.status != RPCStatusCode.NOT_FOUND:
                raise
            return "absent" if run is None else "failed"
        if status is WorkflowExecutionStatus.RUNNING:  # until it published, also once the run is completed
            return "running"
        async with self._unit_of_work.transaction(context) as connection:  # it may have ended since the first look
            return "failed" if await runs_table.published_run_id(connection, SCOPE) is None else "done"

    async def start(
        self,
        context: TenantContext,
        run_id: UUID,
        *,
        snapshot_id: UUID,
        inventory_snapshot_id: UUID,
        actor: audit.Actor,
    ) -> None:
        """Start the run on all the weekly history of the snapshot, from the week after its last one. Starting it again
        starts nothing. Without a free place it starts nothing either: the run stays `absent`, and the caller asks
        again."""
        window = (await ingestion.get_snapshot(self._unit_of_work, context, snapshot_id)).window
        if window is None:
            raise ValueError("the snapshot has no rows")
        as_of = window.last + WEEK
        request = RunRequest(
            scope=SCOPE,
            snapshot_id=snapshot_id,
            inventory_snapshot_id=inventory_snapshot_id,
            as_of=as_of,
            horizon=QUARTER,
            window=min((as_of - window.first) // WEEK, MAX_WINDOW),
            backtest_horizon=QUARTER,
            step=QUARTER,
            decision_lag=DECISION_LAG,
            origins=ORIGINS,
        )

        async def start(context: TenantContext, request: RunRequest, place: RunPlace, asked_by: str | None) -> UUID:
            return await start_forecast_run(
                self._client, self._grants, self._runs, context, request, place, requested_by=asked_by
            )

        snapshot = await check_snapshot(self._unit_of_work, context, request)
        try:
            async with self._unit_of_work.transaction(context) as connection:
                await request_run(connection, start, context, request, run_id, snapshot, self._caps, actor=actor)
        except RunLimitReached:
            logger.info("the first forecast run waits for a free place")
