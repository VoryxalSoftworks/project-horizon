"""The plan's numbers as a dependency of another module's route: `copilot.http.router.metrics_router` (issue #563)."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Serving
from horizon.core.http.errors import WorkflowsUnavailable, raises
from horizon.core.http.resources import WorkflowsIfAny
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantWorkflows
from horizon.modules.planning.application.edits import lost_edits
from horizon.modules.planning.application.plan_metrics import PlanAnswer, read_plan_metrics, read_run_metrics
from horizon.modules.planning.domain.errors import GridLoadFailed, GridNotReady, PlanVersionNotFound
from horizon.modules.planning.domain.plan_metrics import AnswerRow, Question
from horizon.modules.planning.http.grid import LOST_AFTER, starter
from horizon.modules.planning.workflows.grid_load_starter import try_start_edits


@dataclass(frozen=True, slots=True)
class PlanMetrics:
    """`read_plan_metrics` and `read_run_metrics`, bound to the request's workflows."""

    workflows: TenantWorkflows | None

    async def plan(
        self,
        unit_of_work: UnitOfWork,
        serving: Serving,
        context: TenantContext,
        version_id: UUID | None,
        question: Question,
    ) -> PlanAnswer:
        found = await read_plan_metrics(
            unit_of_work, serving, context, version_id, question, start_load=starter(self.workflows)
        )
        if found.pending:  # as in the grid: edits whose start was lost are asked for again
            lost = await lost_edits(unit_of_work, context, found.version_id, after=LOST_AFTER)
            if lost is not None:
                await try_start_edits(self.workflows, context, found.version_id, lost)
        return found

    async def run(
        self, unit_of_work: UnitOfWork, serving: Serving, context: TenantContext, run_id: UUID, question: Question
    ) -> tuple[AnswerRow, ...] | None:
        return await read_run_metrics(unit_of_work, serving, context, run_id, question)


@raises(PlanVersionNotFound, GridNotReady, GridLoadFailed, WorkflowsUnavailable)
def plan_metrics(workflows: WorkflowsIfAny) -> PlanMetrics:
    return PlanMetrics(workflows)
