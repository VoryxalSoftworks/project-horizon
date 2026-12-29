"""What starts a forecast run and how long it may take, without the `ml` group: the API and the scheduler start
runs, and their image does not have that group. The workflow and its steps (`forecast_run`) import these names from
here."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from horizon.core.workflows.conventions import TenantScoped
from horizon.core.workflows.projection_queue import LOAD_WINDOW
from horizon.modules.forecasting.domain.runs import Json, RunManifest, RunRequest, pins_from

FORECAST_TASK_QUEUE = "horizon-forecast"
# Compute alone: one run holds a tenant's panel in memory, so its workers take one at a time
# (`max_concurrent_activities=1`). A run waits for one in Temporal, where no attempt's timeout runs, and the
# small steps on FORECAST_TASK_QUEUE never wait behind a compute.
FORECAST_COMPUTE_QUEUE = "horizon-forecast-compute"
RUN_KIND = "forecast-run"  # the workflow's type and the `kind` of its id
# Every step has a window, retries included, and the grant covers their sum, so a run that fails is still marked
# failed under a valid grant. A run that needs more compute is started again as a new run, or moves to the cluster
# runner (§12).
STEP_WINDOW = timedelta(minutes=10)  # register, verify, complete
# The step that marks a run that did not complete goes on for longer: until it is done, the run holds one of its
# tenant's places (#284). After the grant's end it can do nothing, and the place is free by then.
END_WINDOW = timedelta(hours=2)
COMPUTE_ATTEMPT = timedelta(hours=2)
COMPUTE_WINDOW = timedelta(hours=5)  # waiting for a compute worker included
PUBLISH_WINDOW = timedelta(minutes=30)  # publication waits for projections that may still be loading
# The projection load (issue #18), on its own queue (horizon.core.workflows.projection_queue): workflows/projection.py.
PROJECT = "forecasting.project"
# The segments of the run's item-locations (issue #111): the inventory module's step, on the compute queue.
SEGMENT = "inventory.segment"
SEGMENT_ATTEMPT = timedelta(minutes=30)
SEGMENT_WINDOW = COMPUTE_WINDOW  # it waits for a compute worker too
# More attempts than other steps, about half an hour of them: during a deploy, a compute worker of the version before
# may take the step and does not have it.
SEGMENT_ATTEMPTS = 30
# 12 h 40 min: the grant's TTL. `domain.runs.RUN_LIFETIME` says the same, for who reads a run; a test keeps them equal.
RUN_BUDGET = COMPUTE_WINDOW + SEGMENT_WINDOW + LOAD_WINDOW + PUBLISH_WINDOW + 5 * STEP_WINDOW + timedelta(minutes=20)


@dataclass(frozen=True, kw_only=True)
class RunInput(TenantScoped):
    run_id: str
    manifest: str = ""  # RunManifest as JSON, see `manifest_json`; empty when `request` is given
    compute_queue: str = FORECAST_COMPUTE_QUEUE
    # RunRequest as JSON (`request_json`): a run started through the API, whose settings the worker resolves into
    # the manifest's configuration when it registers the run.
    request: str = ""
    requested_by: str = ""  # the user who asked for the run, or saved its schedule; empty for an API key
    # Whether the run has the step of the segments. A run started before the step existed has a grant for the time
    # without it, so it goes on without.
    segments: bool = False
    # The most series its snapshot may have; 0 for a run started before the cap was enforced.
    max_series: int = 0


@dataclass(frozen=True, kw_only=True)
class ProjectInput(TenantScoped):
    """The load of one run's projections: a step of the run, and the re-drive, which the operator command starts."""

    run_id: str


def _inventory(snapshot_id: UUID | None) -> dict[str, str]:
    """Absent for a run without an inventory snapshot, whose input stays as it was: a request's digest is in the
    run's id."""
    return {} if snapshot_id is None else {"inventory_snapshot_id": str(snapshot_id)}


def _inventory_of(raw: dict[str, str]) -> UUID | None:
    found = raw.get("inventory_snapshot_id")
    return None if found is None else UUID(found)


def _models(request: RunRequest) -> dict[str, Json]:
    """What says which models a series has. Absent when not given, as `_inventory`."""
    found: dict[str, Json] = {}
    if request.pins is not None:
        found["pins"] = [pin.as_json() for pin in request.pins]
    if request.previous_run_id is not None:
        found["previous_run_id"] = str(request.previous_run_id)
    return found


def manifest_json(manifest: RunManifest) -> str:
    return json.dumps(
        {
            **_inventory(manifest.inventory_snapshot_id),
            "scope": manifest.scope,
            "snapshot_id": str(manifest.snapshot_id),
            "as_of": manifest.as_of.isoformat(),
            "horizon": manifest.horizon,
            "configuration": dict(manifest.configuration),
        },
        sort_keys=True,
    )


def parse_manifest(body: str) -> RunManifest:
    raw = json.loads(body)
    return RunManifest(
        raw["scope"],
        UUID(raw["snapshot_id"]),
        date.fromisoformat(raw["as_of"]),
        int(raw["horizon"]),
        raw["configuration"],
        _inventory_of(raw),
    )


def request_json(request: RunRequest) -> str:
    return json.dumps(
        {
            **_inventory(request.inventory_snapshot_id),
            **_models(request),
            "scope": request.scope,
            "snapshot_id": str(request.snapshot_id),
            "as_of": request.as_of.isoformat(),
            "horizon": request.horizon,
            "window": request.window,
            "backtest": {
                "horizon": request.backtest_horizon,
                "step": request.step,
                "decision_lag": list(request.decision_lag),
                "origins": request.origins,
            },
        },
        sort_keys=True,
    )


def parse_request(body: str) -> RunRequest:
    raw = json.loads(body)
    backtest = raw["backtest"]
    first, last = backtest["decision_lag"]
    return RunRequest(
        scope=raw["scope"],
        snapshot_id=UUID(raw["snapshot_id"]),
        as_of=date.fromisoformat(raw["as_of"]),
        horizon=int(raw["horizon"]),
        window=int(raw["window"]),
        backtest_horizon=int(backtest["horizon"]),
        step=int(backtest["step"]),
        decision_lag=(int(first), int(last)),
        origins=int(backtest["origins"]),
        inventory_snapshot_id=_inventory_of(raw),
        pins=pins_from(raw["pins"]) if "pins" in raw else None,
        previous_run_id=UUID(raw["previous_run_id"]) if "previous_run_id" in raw else None,
    )
