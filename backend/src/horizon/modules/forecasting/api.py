"""Public interface of the forecasting module, the only file other modules may import.

`profile_series` classifies the series of a demand snapshot and corrects their outliers and stockouts for one
forecast run (issue #24); given an inventory snapshot it also finds the stockouts that the demand does not mark
(issue #230). `backtest_series` measures the models on the same history: rolling origins choose one
per series, and a holdout that no choice has seen scores it (issue #25); given an inventory snapshot, the
stockouts it finds are neither scored nor trained on as recorded (issue #266). `CHALLENGERS` (ETS and TSB, issue
#150; Croston, SBA and ADIDA, issue #99; Theta and the naive family, issue #26) compete with seasonal naive
there, and `choose_top_k` averages the best of them per series (issue #28; `choose_lowest_error` was the rule before): a
caller passes both, and the defaults stay seasonal naive alone.

A forecast run (issue #101) is `ForecastRunWorkflow` on `FORECAST_TASK_QUEUE`, with its compute step on
`FORECAST_COMPUTE_QUEUE`: it registers the run and its
manifest, profiles, backtests with the challengers, forecasts each series with its chosen models, verifies the
outputs, completes the run with its outbox event and publishes it (`application.runs`). `start_forecast_run` and
`cancel_forecast_run` are the API's side; `published_run` is what planners see.

Exports of a completed run (issue #151) and of a plan version (issue #314) are
`ForecastExportWorkflow` on `EXPORT_TASK_QUEUE` (`export_activities`); the API reaches them through
`horizon.modules.forecasting.http.router`, which needs no `ml`.

Where ClickHouse is configured, a completed run is loaded into it before it is published (issue #18):
`PROJECTION_TASK_QUEUE` runs the load (`projection_activities`), and publication waits until
`forecasting.run_projections` records it (`application.projections`). The same queue runs the projections'
operations (issue #281): `PROJECTION_WORKFLOWS`, the weekly retention pass, the re-drive of one run's load,
and the weekly pass that deletes old runs (issue #463).

The inventory module adds a step to every run between compute and verify (issue #111): `ForecastRunWorkflow` runs
the activity `SEGMENT` on the compute queue. `run_history` and `RunTables` are what that step reads and writes with,
and the inventory policies it adds (issue #33) come from `read_forecast` and `read_forecast_errors`.

All of it needs the `ml` dependency group, which the API's image does not have.
"""

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from horizon.core.clickhouse import ClickHouse, TenantIdentities
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.ranges import group_range
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.ml.backtest import BacktestSettings, Choose, Model, RollingErrors, Runner, choose_lowest_error
from horizon.ml.challengers import CHALLENGERS
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.selection import choose_top_k
from horizon.modules.forecasting.application.backtesting import (
    SCORES_SCHEMA,
    SELECTION_SCHEMA,
    BacktestInputs,
    backtest_series,
    errors_of,
    origin_schema,
    read_backtest,
    read_backtest_scores,
    read_calibration,
    read_selection,
    read_selection_weights,
)
from horizon.modules.forecasting.application.calendar import CALENDAR, read_calendar_features
from horizon.modules.forecasting.application.export_files import PlanRows, ReleaseRows
from horizon.modules.forecasting.application.forecast import ERRORS as FORECAST_ERRORS
from horizon.modules.forecasting.application.forecast import (
    FORECAST,
    ForecastInputs,
    forecast_schema,
    read_forecast,
    read_forecast_errors,
)
from horizon.modules.forecasting.application.grid_history import load_grid_history
from horizon.modules.forecasting.application.grid_series import GridSeries, load_grid_series
from horizon.modules.forecasting.application.inventory_health import balances_are_there, newest_balances
from horizon.modules.forecasting.application.pretrained import weights_ready
from horizon.modules.forecasting.application.profiling import (
    CORRECTIONS_SCHEMA,
    PROFILES_SCHEMA,
    ProfilingInputs,
    profile_series,
    read_corrections,
    read_profiles,
)
from horizon.modules.forecasting.application.projections import project_run, projection_ready
from horizon.modules.forecasting.application.run_history import RunDemand, RunHistory, run_demand, run_history
from horizon.modules.forecasting.application.run_tables import RunTables
from horizon.modules.forecasting.application.runs import (
    COMPLETED_TOPIC,
    FAILED_TOPIC,
    OUTPUT_MANIFEST,
    ProjectionsNotReady,
    RunSettings,
    get_run,
    published_run,
)
from horizon.modules.forecasting.domain.errors import ForecastingError, ModelWeightsUnavailable, RunInputsChanged
from horizon.modules.forecasting.domain.inventory_health import Balances, NoInventoryBalances
from horizon.modules.forecasting.domain.run_policies import RunWithoutPolicies
from horizon.modules.forecasting.domain.runs import (
    DEFAULT_SCOPE,
    OutputsInvalid,
    RunManifest,
    RunNotCompleted,
    RunNotFound,
    RunNotRunning,
    RunRecord,
    RunStatus,
)
from horizon.modules.forecasting.infrastructure.health_reads import balances_outside_run, levels_and_stock
from horizon.modules.forecasting.infrastructure.serving_reads import has_policies
from horizon.modules.forecasting.workflows.export import EXPORT_TASK_QUEUE, ForecastExportWorkflow
from horizon.modules.forecasting.workflows.export_activities import ExportActivities
from horizon.modules.forecasting.workflows.forecast_run import ForecastActivities, ForecastRunWorkflow
from horizon.modules.forecasting.workflows.projection import LOADS_AT_ONCE, ProjectionActivities
from horizon.modules.forecasting.workflows.retention import ProjectionRedriveWorkflow, ProjectionRetentionWorkflow
from horizon.modules.forecasting.workflows.run_input import (
    FORECAST_COMPUTE_QUEUE,
    FORECAST_TASK_QUEUE,
    RUN_BUDGET,
    RUN_KIND,
    SEGMENT,
)
from horizon.modules.forecasting.workflows.run_retention import RunRetentionWorkflow
from horizon.modules.forecasting.workflows.starter import cancel_forecast_run, start_forecast_run
from horizon.modules.ingestion.api import IngestionError

WORKFLOWS: Sequence[type] = (ForecastRunWorkflow,)
PROJECTION_WORKFLOWS: Sequence[type] = (
    ProjectionRetentionWorkflow,
    ProjectionRedriveWorkflow,
    RunRetentionWorkflow,
)


class WorkerResources(Protocol):
    """What the worker gives activities (horizon.entrypoints.worker.Resources)."""

    @property
    def unit_of_work(self) -> UnitOfWork: ...

    @property
    def storage(self) -> ObjectStorage: ...

    @property
    def code_version(self) -> str: ...

    @property
    def model_cache(self) -> Path | None: ...

    @property
    def pretrained_models(self) -> bool: ...

    @property
    def clickhouse(self) -> ClickHouse | None: ...

    @property
    def identities(self) -> TenantIdentities | None: ...


def worker_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The activities of `FORECAST_TASK_QUEUE`, bound to the worker's clients and code version. With ClickHouse,
    publication waits for the run's projections."""
    projected = resources.clickhouse is not None and resources.identities is not None
    projections = (projection_ready(resources.unit_of_work),) if projected else ()
    made = ForecastActivities(
        resources.unit_of_work,
        resources.storage,
        resources.code_version,
        projections,
        pretrained=resources.pretrained_models,
    )
    return (made.register, made.verify, made.complete, made.projections, made.publish, made.end)


def projection_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The activities of `PROJECTION_TASK_QUEUE`. Refuses a worker without ClickHouse: its loads could never run."""
    if resources.clickhouse is None or resources.identities is None:
        raise RuntimeError("the projection queue needs ClickHouse: set HORIZON_CH_URL and HORIZON_CH_KEY")
    made = ProjectionActivities(resources.unit_of_work, resources.storage, resources.clickhouse, resources.identities)
    return (made.project, made.redrive, made.prune, made.expire)


def compute_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The activity of `FORECAST_COMPUTE_QUEUE`: its workers run one at a time."""
    made = ForecastActivities(
        resources.unit_of_work, resources.storage, resources.code_version, model_cache=resources.model_cache
    )
    return (made.compute,)


async def compute_ready(resources: WorkerResources) -> bool:
    """Whether a worker of `FORECAST_COMPUTE_QUEUE` may take work: it has the weights of the pretrained models, which
    every run has where they are on. A run on a worker without them would fail for good."""
    return not resources.pretrained_models or await weights_ready(resources.storage, resources.model_cache)


def export_activities(
    resources: WorkerResources, plan_rows: PlanRows | None = None, release_rows: ReleaseRows | None = None
) -> Sequence[Callable[..., Any]]:
    """The activities of `EXPORT_TASK_QUEUE`. Without `plan_rows` the export of a plan fails, and without
    `release_rows` that of a purchase release."""
    made = ExportActivities(resources.unit_of_work, resources.storage, plan_rows, release_rows)
    return (made.make, made.finish)


EXPORT_WORKFLOWS: Sequence[type] = (ForecastExportWorkflow,)

__all__ = [
    "Balances",
    "NoInventoryBalances",
    "RunWithoutPolicies",
    "balances_are_there",
    "balances_outside_run",
    "has_policies",
    "levels_and_stock",
    "newest_balances",
    "CALENDAR",
    "EXPORT_TASK_QUEUE",
    "EXPORT_WORKFLOWS",
    "export_activities",
    "CHALLENGERS",
    "COMPLETED_TOPIC",
    "FAILED_TOPIC",
    "DEFAULT_SCOPE",
    "FORECAST",
    "FORECAST_ERRORS",
    "errors_of",
    "FORECAST_COMPUTE_QUEUE",
    "FORECAST_TASK_QUEUE",
    "GridSeries",
    "LOADS_AT_ONCE",
    "PROJECTION_TASK_QUEUE",
    "PROJECTION_WORKFLOWS",
    "OUTPUT_MANIFEST",
    "RUN_BUDGET",
    "RUN_KIND",
    "SEGMENT",
    "WORKFLOWS",
    "ForecastInputs",
    "ForecastRunWorkflow",
    "IngestionError",
    "OutputsInvalid",
    "ProjectionMismatch",
    "ProjectionsNotReady",
    "RunDemand",
    "RunHistory",
    "RunManifest",
    "RunNotCompleted",
    "RunNotFound",
    "RunNotRunning",
    "RunRecord",
    "RunSettings",
    "RunStatus",
    "RunTables",
    "WorkerResources",
    "cancel_forecast_run",
    "compute_activities",
    "compute_ready",
    "project_run",
    "projection_activities",
    "projection_ready",
    "forecast_schema",
    "group_range",
    "get_run",
    "load_grid_history",
    "load_grid_series",
    "published_run",
    "run_demand",
    "run_history",
    "read_calendar_features",
    "read_forecast",
    "read_forecast_errors",
    "start_forecast_run",
    "worker_activities",
    "CORRECTIONS_SCHEMA",
    "PROFILES_SCHEMA",
    "SCORES_SCHEMA",
    "SELECTION_SCHEMA",
    "BacktestInputs",
    "BacktestSettings",
    "Choose",
    "CleansingSettings",
    "ForecastingError",
    "Model",
    "ProfilingInputs",
    "RollingErrors",
    "ModelWeightsUnavailable",
    "RunInputsChanged",
    "Runner",
    "backtest_series",
    "choose_lowest_error",
    "choose_top_k",
    "origin_schema",
    "profile_series",
    "read_backtest",
    "read_backtest_scores",
    "read_calibration",
    "read_corrections",
    "read_profiles",
    "read_selection",
    "read_selection_weights",
]
