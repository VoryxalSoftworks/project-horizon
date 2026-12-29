"""The numbers of a plan version by any of its dimensions, for metric queries (issue #563, 07-ai-copilot §2.2). What a
plan is made of, which of its edits count and how its load is started are the grid's (`application.grid`), so both
answer the same number. And the forecast of a run that a plan is built on, from the same rows."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Serving
from horizon.core.data_scope import newest_versions
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.application.grid import StartLoad, loaded
from horizon.modules.planning.domain.errors import PlanVersionNotFound
from horizon.modules.planning.domain.grid import Bucket, Columns, Hierarchy, check_levels, periods_shown
from horizon.modules.planning.domain.plan_metrics import AnswerRow, Question
from horizon.modules.planning.infrastructure import grid_loads_table, grid_reads, plan_metric_reads, versions_table

DEFAULT_SCOPE = "default"


@dataclass(frozen=True, slots=True)
class PlanAnswer:
    version_id: UUID
    run_id: UUID
    bucket: Bucket  # of the periods in the rows
    rows: tuple[AnswerRow, ...]
    seq: int  # the edits up to it are in the plan's numbers
    pending: bool  # whether there are later ones, still to be applied


async def read_plan_metrics(
    unit_of_work: UnitOfWork,
    serving: Serving,
    context: TenantContext,
    version_id: UUID | None,
    question: Question,
    *,
    start_load: StartLoad,
) -> PlanAnswer:
    """The plan version's numbers, or those of the `default` scope's that was published last. Raises
    PlanVersionNotFound, InvalidGridQuery, GridNotReady or GridLoadFailed."""
    if version_id is None:
        async with unit_of_work.transaction(context) as connection:
            version_id = await versions_table.last_published_id(connection, DEFAULT_SCOPE)
        if version_id is None:
            raise PlanVersionNotFound("no plan is published yet")

    def check(counts: Mapping[Hierarchy, int]) -> None:
        check_levels(question.levels, counts)

    plan = await loaded(unit_of_work, context, version_id, check, start_load)
    question.check_types(plan.run.demand_types)
    shown, applied = _shown(question, plan.run), grid_reads.Applied(version_id, plan.progress)
    rows = await plan_metric_reads.read(serving, context, question, plan.source, plan.versions, applied, shown)
    bucket = question.bucket or plan.run.bucket
    return PlanAnswer(version_id, plan.run_id, bucket, rows, plan.progress.seq, plan.progress.pending)


async def read_run_metrics(
    unit_of_work: UnitOfWork, serving: Serving, context: TenantContext, run_id: UUID, question: Question
) -> tuple[AnswerRow, ...] | None:
    """The forecast of a run that a plan is built on, by its members and periods; None for a run that is not loaded
    for one. Raises InvalidGridQuery."""
    async with unit_of_work.transaction(context) as connection:
        run = await grid_loads_table.get_run_periods(connection, run_id)
    if run is None:
        return None
    source = grid_reads.Run(run_id, run.forecast_table, run.by_code)
    versions = {Hierarchy(name.value): id_ for name, id_ in (await newest_versions()).items()}
    return await plan_metric_reads.read(serving, context, question, source, versions, None, _shown(question, run))


def _shown(question: Question, run: grid_loads_table.RunPeriods) -> Columns:
    return periods_shown(question.bucket, question.first, question.last, run.first, run.periods, run.bucket)
