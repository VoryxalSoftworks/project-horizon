"""Forecast runs: a permanent id, a manifest, immutable results and one place that says what is visible
(04-forecasting-engine §12.1).

The steps, each safe to repeat with the same run id:

1. `register_run` records the run and its manifest. The same id with another manifest is refused.
2. `compute_run` profiles, makes the calendar features, backtests and forecasts into the run's prefix in the
   lake; finished tables are kept.
3. `verify_run` re-reads every table the run made against its checksums and writes the output manifest.
4. `complete_run` marks the run completed and writes its `forecasting.run_completed` event in one transaction.
5. `publish_run` moves the scope's published pointer to the run once its projections are ready; never back to
   an older run.

Until step 5, planners see the previous published run of the scope. `end_run` marks a run that failed or was
cancelled: it never completes, so it is never published.
"""

from __future__ import annotations

import hashlib
import io
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from uuid import UUID

from horizon.core.lake import InvalidLakePath, TenantLake
from horizon.core.outbox import write_event
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml import backtest, calibration, cleansing, forecast, global_model, selection, stockouts
from horizon.ml.backtest import BacktestSettings, Runner
from horizon.ml.challengers import CHALLENGERS
from horizon.ml.cleansing import CleansingSettings
from horizon.ml.foundation import MAX_HORIZON, PRETRAINED
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.application.backtesting import BacktestInputs, backtest_series, rule_name
from horizon.modules.forecasting.application.calendar import CalendarInputs, calendar_step, known_by
from horizon.modules.forecasting.application.comparison import comparable
from horizon.modules.forecasting.application.forecast import ForecastInputs, forecast_series
from horizon.modules.forecasting.application.pretrained import run_models
from horizon.modules.forecasting.application.profiling import ProfilingInputs, profile_series
from horizon.modules.forecasting.application.run_places import check_series
from horizon.modules.forecasting.domain.errors import (
    ForecastingError,
    HistoryTooShort,
    InvalidRunRequest,
    RunInputsChanged,
)
from horizon.modules.forecasting.domain.runs import (
    RUN,
    Json,
    OutputsInvalid,
    Pin,
    RunAccuracy,
    RunFailure,
    RunManifest,
    RunNotCompleted,
    RunNotFound,
    RunNotRunning,
    RunRecord,
    RunRequest,
    RunStatus,
    Stability,
    canonical,
    pins_of,
    stability_of,
    supersedes,
)
from horizon.modules.forecasting.infrastructure import accuracy_table, run_starts_table, runs_table
from horizon.modules.ingestion import api as ingestion

COMPLETED_TOPIC = "forecasting.run_completed"
FAILED_TOPIC = "forecasting.run_failed"
OUTPUT_MANIFEST = "output_manifest.json"
_EVENTS = uuid.UUID("4b0c1d0e-5f3a-4e7b-9a61-2f0d8c3b7e15")  # names the events of a run, with its id
logger = logging.getLogger("horizon.forecasting")

# Whether a projection of the run (a serving table) is loaded. None exists yet: ClickHouse loads come with the
# serving read model, and publication waits for every one the caller names.
type Projection = Callable[[TenantContext, UUID], Awaitable[bool]]


class ProjectionsNotReady(RunNotCompleted):
    """A projection of the run is not loaded yet; asking again later can succeed."""

    code = "run_projections_not_ready"
    title = "Forecast run projections are not ready"


BEST_MODEL = rule_name(backtest.choose_lowest_error)  # the rule before #28, for the runs registered with it
TOP_MODELS = rule_name(selection.choose_top_k)
DEFAULT_CHALLENGERS = (*CHALLENGERS, *PRETRAINED)


@dataclass(frozen=True, slots=True)
class RunSettings:
    """How a run forecasts. With the snapshot, the as-of date and the horizon, it is the run's manifest."""

    window: int  # periods of history, with the backtest's holdout
    backtest: BacktestSettings
    cleansing: CleansingSettings = field(default_factory=CleansingSettings)
    challengers: tuple[str, ...] = DEFAULT_CHALLENGERS
    rule: str = TOP_MODELS  # what chooses the models of each series
    inventory: bool = False  # whether the run has an inventory snapshot; its manifest says which
    stability: Stability | None = None  # the run its models are compared with; None for a scope's first
    pins: tuple[Pin, ...] = ()  # the models chosen by hand

    def __post_init__(self) -> None:
        if unknown := set(self.challengers) - set(CHALLENGERS) - set(PRETRAINED):
            raise ValueError(f"unknown challengers: {sorted(unknown)}")
        if self.rule not in (BEST_MODEL, TOP_MODELS):
            raise ValueError(f"unknown rule: {self.rule}")
        if self.rule != TOP_MODELS and (self.stability or self.pins):
            raise ValueError("the rule before #28 neither compares runs nor has pinned models")
        if unknown := {pin.model for pin in self.pins} - {backtest.BENCHMARK, *self.challengers}:
            raise ValueError(f"pinned models the run does not have: {sorted(unknown)}")

    @property
    def pretrained(self) -> dict[str, Json]:
        """The pretrained models the run names, each with its weights' version."""
        return {name: PRETRAINED[name].sha256 for name in self.challengers if name in PRETRAINED}

    def configuration(self) -> dict[str, Json]:
        """Every setting, the models, the choice rule and the method versions, as JSON."""
        backtest_settings: dict[str, Json] = {
            "horizon": self.backtest.horizon,
            "step": self.backtest.step,
            "decision_lag": list(self.backtest.decision_lag),
            "lag_ranges": [list(lags) for lags in self.backtest.lag_ranges],
            "origins": self.backtest.origins,
            "quantiles": list(self.backtest.quantiles),
        }
        cleansing_settings: dict[str, Json] = dict(asdict(self.cleansing))
        methods: dict[str, Json] = {
            "backtest": backtest.METHOD,
            "calibration": calibration.METHOD,
            "cleansing": cleansing.METHOD,
            "forecast": forecast.METHOD,
            "global_model": global_model.METHOD,
        }
        if self.inventory:  # absent otherwise, so runs without it keep their configuration
            methods["stockouts"] = stockouts.METHOD
        if self.rule == TOP_MODELS:  # absent otherwise, so runs of the rule before keep their configuration
            methods["selection"] = selection.METHOD
        configuration: dict[str, Json] = {
            "window": self.window,
            "backtest": backtest_settings,
            "cleansing": cleansing_settings,
            "models": [backtest.BENCHMARK, *(name for name in self.challengers if name != backtest.BENCHMARK)],
            "choose": self.rule,
            "methods": methods,
        }
        if self.pretrained:  # absent otherwise, so runs without them keep their configuration
            configuration["weights"] = self.pretrained
        if self.stability is not None:  # as is what follows
            configuration["stability"] = self.stability.as_json()
        if self.pins:
            configuration["pins"] = [pin.as_json() for pin in self.pins]
        return configuration

    @classmethod
    def from_configuration(cls, configuration: Mapping[str, Json]) -> RunSettings:
        """The settings `configuration()` gave, to compute with. Raises `RunInputsChanged` for one this code does not
        make, such as other method versions: the run would give other results than its manifest says."""
        settings = cls.recorded(configuration)
        if settings.configuration() != dict(configuration):
            raise RunInputsChanged("the run's configuration is not one this code makes")
        return settings

    @classmethod
    def recorded(cls, configuration: Mapping[str, Json]) -> RunSettings:
        """The settings a run was made with, whatever its method versions: to read its stored results, never to
        compute. Raises `RunInputsChanged` for a configuration that cannot be read."""
        try:
            raw_backtest, raw_cleansing = _object(configuration["backtest"]), _object(configuration["cleansing"])
            return cls(
                window=_int(configuration["window"]),
                backtest=BacktestSettings(
                    horizon=_int(raw_backtest["horizon"]),
                    step=_int(raw_backtest["step"]),
                    decision_lag=_lags(raw_backtest["decision_lag"]),
                    lag_ranges=tuple(_lags(lags) for lags in _list(raw_backtest["lag_ranges"])),
                    origins=_int(raw_backtest["origins"]),
                    quantiles=tuple(_float(q) for q in _list(raw_backtest["quantiles"])),
                ),
                cleansing=CleansingSettings(
                    outliers=bool(raw_cleansing["outliers"]),
                    outlier_k=_float(raw_cleansing["outlier_k"]),
                    stockouts=bool(raw_cleansing["stockouts"]),
                    respect_events=bool(raw_cleansing["respect_events"]),
                ),
                challengers=tuple(str(m) for m in _list(configuration["models"]) if m != backtest.BENCHMARK),
                rule=str(configuration["choose"]),
                inventory="stockouts" in _object(configuration["methods"]),
                stability=stability_of(configuration),
                pins=pins_of(configuration),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise RunInputsChanged("the run's configuration cannot be read") from error

    def profiling(self, manifest: RunManifest) -> ProfilingInputs:
        return ProfilingInputs(
            manifest.snapshot_id, manifest.as_of, self.window, self.cleansing, manifest.inventory_snapshot_id
        )

    def backtesting(self, manifest: RunManifest) -> BacktestInputs:
        return BacktestInputs(
            manifest.snapshot_id,
            manifest.as_of,
            self.window,
            self.backtest,
            self.cleansing,
            manifest.inventory_snapshot_id,
            self.stability,
            self.pins,
        )

    def forecasting(self, manifest: RunManifest) -> ForecastInputs:
        return ForecastInputs(
            manifest.snapshot_id,
            manifest.as_of,
            self.window,
            manifest.horizon,
            self.backtest.quantiles,
            self.cleansing,
            manifest.inventory_snapshot_id,
        )


def _object(value: Json) -> dict[str, Json]:
    if not isinstance(value, dict):
        raise TypeError("expected an object")
    return value


def _list(value: Json) -> list[Json]:
    if not isinstance(value, list):
        raise TypeError("expected a list")
    return value


def _int(value: Json) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError("expected an integer")
    return value


def _float(value: Json) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise TypeError("expected a number")
    return float(value)


def _lags(value: Json) -> tuple[int, int]:
    first, last = _list(value)
    return _int(first), _int(last)


def _challengers_of(request: RunRequest, pretrained: bool) -> tuple[str, ...]:
    """The default challengers, without the pretrained models where the environment has them off or the run is longer
    than they forecast in one pass (`MAX_HORIZON`). One that is pinned stays: a run without its weights says why it
    fails."""
    has_them = pretrained and max(request.horizon, request.backtest_horizon) <= MAX_HORIZON
    pinned = {pin.model for pin in request.pins or ()}
    return tuple(name for name in DEFAULT_CHALLENGERS if name not in PRETRAINED or has_them or name in pinned)


def manifest_of(request: RunRequest, *, pretrained: bool) -> RunManifest:
    """The manifest of a run asked for through the API: its settings with this code's models, choice rule and
    method versions. `pretrained` is whether the environment runs the pretrained models (`HORIZON_PRETRAINED_MODELS`).
    `InvalidRunRequest` when they cannot make a run."""
    try:
        settings = RunSettings(
            window=request.window,
            backtest=BacktestSettings(
                horizon=request.backtest_horizon,
                step=request.step,
                decision_lag=request.decision_lag,
                origins=request.origins,
            ),
            challengers=_challengers_of(request, pretrained),
            inventory=request.inventory_snapshot_id is not None,
            stability=None if request.previous_run_id is None else Stability(request.previous_run_id),
            pins=request.pins or (),
        )
        return RunManifest(
            request.scope,
            request.snapshot_id,
            request.as_of,
            request.horizon,
            settings.configuration(),
            request.inventory_snapshot_id,
        )
    except ValueError as error:
        raise InvalidRunRequest(str(error)) from None


async def register_run(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    run_id: UUID,
    manifest: RunManifest,
    *,
    code_version: str,
    actor: audit.Actor,
    requested_by: str | None = None,
) -> RunRecord:
    """Record the run with its manifest, as `running`. The same id with the same manifest returns the run as it
    is; with another, raises `RunInputsChanged`. One that ended before it was registered raises `RunNotRunning`.
    `code_version` is the worker's that records it; `requested_by` is the user to tell how it ended."""
    settings = RunSettings.from_configuration(manifest.configuration)  # refuse what this code cannot run, first
    if settings.pretrained and max(manifest.horizon, settings.backtest.horizon) > MAX_HORIZON:
        raise ForecastingError(f"a run with a pretrained model forecasts at most {MAX_HORIZON} periods")
    if settings.inventory != (manifest.inventory_snapshot_id is not None):
        raise RunInputsChanged("the run's configuration and its inventory snapshot do not go together")
    snapshot = await ingestion.get_snapshot(unit_of_work, context, manifest.snapshot_id)  # raises for one not here
    if settings.stability is not None:
        try:
            before = await get_run(unit_of_work, context, settings.stability.previous_run)
        except RunNotFound:
            raise RunInputsChanged("the run to compare with does not exist") from None
        if before.scope != manifest.scope or not await comparable(
            unit_of_work,
            context,
            before,
            grain=snapshot.grain,
            as_of=manifest.as_of,
            holdout=settings.backtest.horizon,
        ):
            raise RunInputsChanged("the run cannot be compared with the one its configuration names")
    if manifest.inventory_snapshot_id is not None:
        await ingestion.get_inventory_snapshot(unit_of_work, context, manifest.inventory_snapshot_id)
    async with unit_of_work.transaction(context) as connection:
        values: dict[str, object] = {
            "scope": manifest.scope,
            "snapshot_id": manifest.snapshot_id,
            "inventory_snapshot_id": manifest.inventory_snapshot_id,
            "as_of": manifest.as_of,
            "horizon": manifest.horizon,
            "configuration": dict(manifest.configuration),
            "configuration_sha256": manifest.configuration_sha256,
            "code_version": code_version,
            "requested_by": requested_by,
        }
        await run_starts_table.lock_run(connection, context.tenant_id, run_id)
        if await run_starts_table.start_ended(connection, run_id):
            raise RunNotRunning("the run ended before it was registered")
        inserted = await runs_table.insert_run(connection, context.tenant_id, run_id, values)
        if inserted:
            details = {"snapshot_id": str(manifest.snapshot_id), "configuration_sha256": manifest.configuration_sha256}
            if manifest.inventory_snapshot_id is not None:
                details["inventory_snapshot_id"] = str(manifest.inventory_snapshot_id)
            await audit.record(
                connection, context.tenant_id, actor, "forecast_run.registered", target=(RUN, run_id), details=details
            )
        run = await runs_table.get_run(connection, run_id)
    assert run is not None  # inserted or there already, in this tenant (RLS)
    if not run.has_manifest(manifest):
        raise RunInputsChanged("this run id has another manifest")
    if not inserted and run.code_version != code_version:
        # The configuration's method versions are what the results depend on; the recorded version stays.
        logger.warning(
            "forecast run resumed by another code version",
            extra={"run_id": str(run_id), "recorded": run.code_version, "current": code_version},
        )
    return run


async def refuse_too_many_series(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    run_id: UUID,
    max_series: int,
    *,
    storage: ObjectStorage | None = None,
) -> None:
    """Raise `TooManySeries` for a run whose snapshot has more than `max_series` (0: a run started without the cap).
    With `storage`, a snapshot that nobody counted is read and counted first, once: the count is kept."""
    if not max_series:
        return
    run = await get_run(unit_of_work, context, run_id)
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    async with unit_of_work.transaction(context) as connection:
        settled = await check_series(connection, snapshot, max_series)
    if settled or storage is None:
        return
    await ingestion.profile_snapshot(unit_of_work, storage, context, snapshot.batch_id)
    async with unit_of_work.transaction(context) as connection:
        await check_series(connection, snapshot, max_series)


async def get_run(unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> RunRecord:
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id)
    if run is None:
        raise RunNotFound("no such forecast run")
    return run


async def published_run(unit_of_work: UnitOfWork, context: TenantContext, scope: str) -> RunRecord | None:
    """The run planners see in `scope`, if one was published."""
    async with unit_of_work.transaction(context) as connection:
        run_id = await runs_table.published_run_id(connection, scope)
        return None if run_id is None else await runs_table.get_run(connection, run_id)


async def compute_run(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    run_id: UUID,
    *,
    runner: Runner = map,
    model_cache: Path | None = None,
) -> list[str]:
    """Profile, backtest and forecast the run; returns the names of its tables. Raises `RunNotRunning` for a run
    that failed or was cancelled, `HistoryTooShort` for a history that cannot make a run, and `ModelWeightsUnavailable`
    for a pretrained model without its weights."""
    run = await _running(unit_of_work, context, run_id)
    manifest = RunManifest(
        run.scope, run.snapshot_id, run.as_of, run.horizon, run.configuration, run.inventory_snapshot_id
    )
    settings = RunSettings.from_configuration(run.configuration)
    try:
        settings.backtest.rolling_cuts(settings.window)  # before any work: trying again cannot change it
    except ValueError as error:
        raise HistoryTooShort(str(error)) from None
    models = await run_models(storage, settings.challengers, model_cache)
    calendar_inputs = CalendarInputs(
        run.snapshot_id, run.as_of, settings.window, run.horizon, known_by(run.as_of, run.created_at)
    )
    names = await calendar_step(unit_of_work, storage, context, run_id, calendar_inputs)  # cleansing and lgbm read it
    names += await profile_series(unit_of_work, storage, context, run_id, settings.profiling(manifest))
    names += await backtest_series(
        unit_of_work,
        storage,
        context,
        run_id,
        settings.backtesting(manifest),
        models=models,
        choose=backtest.choose_lowest_error,
        weigh=selection.choose_top_k if settings.rule == TOP_MODELS else None,
        runner=runner,
    )
    names += await forecast_series(
        unit_of_work, storage, context, run_id, settings.forecasting(manifest), models=models, runner=runner
    )
    return names


@dataclass(frozen=True, slots=True)
class OutputManifest:
    body: bytes
    sha256: str


async def verify_run(storage: ObjectStorage, context: TenantContext, run_id: UUID, names: Sequence[str]) -> str:
    """Check every table of the run against the checksums it was written with, write the output manifest (each
    table's parts, rows and SHA-256) and return the manifest's SHA-256. Raises `OutputsInvalid` for a missing or
    changed part: the run does not complete."""
    lake = TenantLake(storage, context)
    tables: list[Json] = []
    try:
        for name in names:
            listed = await lake.verify_table(lake.layout.forecast_run_table(run_id, name))
            parts: list[Json] = [{"name": p.name, "rows": p.rows, "sha256": p.sha256} for p in listed.parts]
            tables.append({"name": name, "rows": listed.rows, "parts": parts})
    except InvalidLakePath as error:
        raise OutputsInvalid(f"the run's outputs failed verification: {error}") from None
    body = canonical({"run_id": str(run_id), "tables": tables})
    await lake.write_file(lake.layout.forecast_run(run_id), OUTPUT_MANIFEST, io.BytesIO(body), "application/json")
    return hashlib.sha256(body).hexdigest()


async def complete_run(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    run_id: UUID,
    output_manifest_sha256: str,
    *,
    actor: audit.Actor,
    accuracy: RunAccuracy | None = None,
) -> RunRecord:
    """Mark the run completed, with its `accuracy` at the decision lag, and write its `forecasting.run_completed`
    event, in one transaction. A completed run is returned as it is; one that failed or was cancelled raises
    `RunNotRunning`."""
    async with unit_of_work.transaction(context) as connection:
        run = await runs_table.get_run(connection, run_id, lock=True)
        if run is None:
            raise RunNotFound("no such forecast run")
        if run.status is RunStatus.COMPLETED:
            return run
        if run.status is not RunStatus.RUNNING:
            raise RunNotRunning(f"the run is {run.status.value}")
        await runs_table.finish_run(connection, run_id, RunStatus.COMPLETED, output_manifest_sha256)
        if accuracy is not None:
            await accuracy_table.record_accuracy(connection, context.tenant_id, run_id, accuracy)
        payload = {
            "run_id": str(run_id),
            "scope": run.scope,
            "snapshot_id": str(run.snapshot_id),
            "as_of": run.as_of.isoformat(),
            "output_manifest_sha256": output_manifest_sha256,
            "requested_by": run.requested_by,
        }
        await write_event(connection, context, _event_id(COMPLETED_TOPIC, run_id), COMPLETED_TOPIC, payload)
        await audit.record(connection, context.tenant_id, actor, "forecast_run.completed", target=(RUN, run_id))
        done = await runs_table.get_run(connection, run_id)
    assert done is not None
    logger.info("forecast run completed", extra={"run_id": str(run_id)})
    return done


async def publish_run(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    run_id: UUID,
    *,
    actor: audit.Actor,
    projections: Sequence[Projection] = (),
) -> bool:
    """Move the run's scope's published pointer to it, once every projection is ready; whether the pointer is at
    the run now. A newer run already published keeps the pointer: this returns False.

    Raises `RunNotCompleted` for a run that is not completed and `ProjectionsNotReady` while a projection loads."""
    run = await get_run(unit_of_work, context, run_id)
    if run.status is not RunStatus.COMPLETED:
        raise RunNotCompleted(f"the run is {run.status.value}")
    for ready in projections:
        if not await ready(context, run_id):
            raise ProjectionsNotReady("a projection of the run is not loaded yet")
    async with unit_of_work.transaction(context) as connection:
        published = {"scope": run.scope}
        if await runs_table.claim_pointer(connection, context.tenant_id, run.scope, run_id):
            await audit.record(
                connection, context.tenant_id, actor, "forecast_run.published", target=(RUN, run_id), details=published
            )
            return True
        current_id = await runs_table.published_run_id(connection, run.scope, lock=True)  # serialises publishers
        if current_id == run_id:
            return True
        current = await runs_table.get_run(connection, current_id) if current_id else None
        if current is not None and not supersedes(run, current):
            return False
        await runs_table.move_pointer(connection, run.scope, run_id)
        await audit.record(
            connection, context.tenant_id, actor, "forecast_run.published", target=(RUN, run_id), details=published
        )
    logger.info("forecast run published", extra={"run_id": str(run_id), "scope": run.scope})
    return True


async def end_run(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    run_id: UUID,
    status: RunStatus,
    *,
    actor: audit.Actor,
    failure: RunFailure | None = None,
) -> RunStatus:
    """Mark a running run `failed`, with why, or `cancelled`, and return its status: a completed one stays completed. A
    failed one writes its `forecasting.run_failed` event in the same transaction.

    A run that nobody registered raises `RunNotFound`. Its start is marked as ended first: that frees its place, and the
    run is not registered any more."""
    if status not in (RunStatus.FAILED, RunStatus.CANCELLED):
        raise ValueError("a run ends failed or cancelled")
    if failure is not None and status is not RunStatus.FAILED:
        raise ValueError("only a failed run has a failure")
    code = None if failure is None else failure.value
    async with unit_of_work.transaction(context) as connection:
        await run_starts_table.lock_run(connection, context.tenant_id, run_id)
        run = await runs_table.get_run(connection, run_id, lock=True)
        if run is None:
            await run_starts_table.end_start(connection, context.tenant_id, run_id)
        elif run.status is not RunStatus.RUNNING:
            return run.status
        else:
            await runs_table.finish_run(connection, run_id, status, error_code=code)
            action = "forecast_run.cancelled" if status is RunStatus.CANCELLED else "forecast_run.failed"
            if status is RunStatus.FAILED:
                payload = {"run_id": str(run_id), "scope": run.scope, "requested_by": run.requested_by}
                await write_event(connection, context, _event_id(FAILED_TOPIC, run_id), FAILED_TOPIC, payload)
            details: dict[str, str | int | None] = {} if code is None else {"error_code": code}
            await audit.record(connection, context.tenant_id, actor, action, target=(RUN, run_id), details=details)
    if run is None:  # raised here, after the commit that freed its place
        raise RunNotFound("no such forecast run")
    logger.info("forecast run ended", extra={"run_id": str(run_id), "status": status.value, "error_code": code})
    return status


def _event_id(topic: str, run_id: UUID) -> UUID:
    return uuid.uuid5(_EVENTS, f"{topic}:{run_id}")


async def _running(unit_of_work: UnitOfWork, context: TenantContext, run_id: UUID) -> RunRecord:
    run = await get_run(unit_of_work, context, run_id)
    if run.status not in (RunStatus.RUNNING, RunStatus.COMPLETED):
        raise RunNotRunning(f"the run is {run.status.value}")
    return run
