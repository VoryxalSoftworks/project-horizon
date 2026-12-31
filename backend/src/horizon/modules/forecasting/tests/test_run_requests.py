"""A run asked for through the API (#152) becomes the same manifest as one built from the run settings, and its
request survives the trip through the workflow's input."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import fields, replace
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from horizon.core.tenancy import TenantContext
from horizon.ml.backtest import BacktestSettings
from horizon.ml.challengers import CHALLENGERS
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.application import run_requests, runs
from horizon.modules.forecasting.application.runs import RunSettings, manifest_of
from horizon.modules.forecasting.domain.errors import InvalidRunRequest
from horizon.modules.forecasting.domain.run_places import RunCaps, RunPlace
from horizon.modules.forecasting.domain.runs import Pin, RunManifest, RunRequest, Stability
from horizon.modules.forecasting.workflows import forecast_run
from horizon.modules.forecasting.workflows.run_input import (
    COMPUTE_WINDOW,
    RUN_BUDGET,
    SEGMENT_WINDOW,
    RunInput,
    manifest_json,
    parse_manifest,
    parse_request,
    request_json,
)

REQUEST = RunRequest(
    scope="default",
    snapshot_id=uuid.uuid4(),
    as_of=date(2026, 11, 30),
    horizon=4,
    window=104,
    backtest_horizon=4,
    step=4,
    decision_lag=(2, 3),
    origins=3,
)


def test_a_request_becomes_the_manifest_of_its_settings() -> None:
    manifest = manifest_of(REQUEST, pretrained=True)
    settings = RunSettings(window=104, backtest=BacktestSettings(horizon=4, step=4, decision_lag=(2, 3), origins=3))

    assert (manifest.scope, manifest.snapshot_id, manifest.as_of, manifest.horizon) == (
        "default",
        REQUEST.snapshot_id,
        date(2026, 11, 30),
        4,
    )
    assert dict(manifest.configuration) == settings.configuration()


def models_of(request: RunRequest, *, pretrained: bool = True) -> tuple[str, ...]:
    return RunSettings.from_configuration(manifest_of(request, pretrained=pretrained).configuration).challengers


def test_a_request_past_64_periods_leaves_the_pretrained_model_out() -> None:
    assert "chronos_bolt_small" in models_of(replace(REQUEST, horizon=64, backtest_horizon=64, window=400))
    for change in ({"horizon": 65}, {"backtest_horizon": 65}):
        assert models_of(replace(REQUEST, window=400, **change)) == tuple(CHALLENGERS)  # type: ignore[arg-type]


def test_a_request_where_pretrained_models_are_off_leaves_it_out() -> None:
    assert models_of(REQUEST, pretrained=False) == tuple(CHALLENGERS)


CHRONOS_PIN = Pin(model="chronos_bolt_small", item_code="A")


def test_a_pretrained_model_chosen_by_hand_is_in_the_run_where_they_are_off() -> None:
    """The run then fails with `model_weights_unavailable` where the lake has none, which its reader sees. Left out,
    the run could not be registered, and nobody would see why."""
    assert "chronos_bolt_small" in models_of(replace(REQUEST, pins=(CHRONOS_PIN,)), pretrained=False)


def test_a_pretrained_model_cannot_be_pinned_past_64_periods() -> None:
    replace(REQUEST, horizon=64, pins=(CHRONOS_PIN,)).check_pins()
    replace(REQUEST, horizon=65, pins=(Pin(model="ets", item_code="A"),)).check_pins()
    for change in ({"horizon": 65}, {"backtest_horizon": 65}):
        with pytest.raises(InvalidRunRequest, match="chronos_bolt_small forecasts at most 64 periods"):
            replace(REQUEST, pins=(CHRONOS_PIN,), **change).check_pins()  # type: ignore[arg-type]


def test_a_long_run_leaves_the_pretrained_model_out_of_the_published_runs_pins() -> None:
    """Whoever asks for it may not know of the pin, and the web app has no way to remove one."""
    ets = Pin(model="ets", item_code="B")
    assert REQUEST.pins_of_published((CHRONOS_PIN, ets)) == (CHRONOS_PIN, ets)
    assert replace(REQUEST, horizon=65).pins_of_published((CHRONOS_PIN, ets)) == (ets,)


@pytest.mark.parametrize("on", [True, False])
def test_the_worker_registers_a_request_with_the_models_of_its_environment(
    monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    registered: list[RunManifest] = []

    async def register(*args: Any, **_: object) -> SimpleNamespace:
        registered.append(args[3])
        return SimpleNamespace(status=SimpleNamespace(value="running"))

    monkeypatch.setattr(runs, "register_run", register)
    monkeypatch.setattr(forecast_run, "_tenant", lambda: TenantContext(uuid.uuid4()))
    monkeypatch.setattr(forecast_run, "_actor", lambda: audit.Actor.system("test"))
    asked: Any = SimpleNamespace(
        run_id=str(uuid.uuid4()), manifest="", request=request_json(REQUEST), requested_by=None, max_series=0
    )
    made = forecast_run.ForecastActivities(None, None, "test", pretrained=on)  # type: ignore[arg-type]
    asyncio.run(made.register(asked))

    models = registered[0].configuration["models"]
    assert isinstance(models, list) and ("chronos_bolt_small" in models) is on


def test_a_request_survives_the_workflow_input() -> None:
    assert parse_request(request_json(REQUEST)) == REQUEST


def test_a_request_keeps_its_inventory_snapshot() -> None:
    asked = replace(REQUEST, inventory_snapshot_id=uuid.uuid4())
    manifest = manifest_of(asked, pretrained=True)
    assert parse_request(request_json(asked)) == asked
    assert parse_manifest(manifest_json(manifest)) == manifest
    assert manifest.inventory_snapshot_id == asked.inventory_snapshot_id


def test_a_request_keeps_its_pins_and_the_run_it_is_compared_with() -> None:
    pins = (Pin(model="ets", item_code="A", channel_code="web"),)
    asked = replace(REQUEST, pins=pins, previous_run_id=uuid.uuid4())
    assert parse_request(request_json(asked)) == asked
    manifest = manifest_of(asked, pretrained=True)
    settings = RunSettings.from_configuration(manifest.configuration)
    assert asked.previous_run_id is not None
    assert (settings.pins, settings.stability) == (pins, Stability(asked.previous_run_id))
    # Without pins a request has those of the published run; with an empty list it has none.
    cleared = replace(REQUEST, pins=())
    assert parse_request(request_json(cleared)) == cleared and request_json(cleared) != request_json(REQUEST)


def test_the_input_of_a_run_without_inventory_is_as_before() -> None:
    """Its digest is in the run's id, and a worker of the version before reads it."""
    asked = replace(REQUEST, snapshot_id=uuid.UUID(int=7))
    assert request_json(asked) == (
        '{"as_of": "2026-11-30", "backtest": {"decision_lag": [2, 3], "horizon": 4, "origins": 3, "step": 4}, '
        '"horizon": 4, "scope": "default", "snapshot_id": "00000000-0000-0000-0000-000000000007", "window": 104}'
    )
    assert set(json.loads(manifest_json(manifest_of(asked, pretrained=True)))) == {
        "scope",
        "snapshot_id",
        "as_of",
        "horizon",
        "configuration",
    }


@pytest.mark.parametrize(
    "change",
    [{"scope": "Bad Scope"}, {"horizon": 0}, {"origins": 0}, {"decision_lag": (3, 9)}, {"decision_lag": (3, 2)}],
)
def test_a_request_that_cannot_make_a_run_is_refused(change: dict[str, object]) -> None:
    fields = {**{name: getattr(REQUEST, name) for name in RunRequest.__dataclass_fields__}, **change}
    with pytest.raises(ValueError):  # noqa: PT011 - the domain's validation
        RunRequest(**fields)


@pytest.mark.parametrize(
    ("actor", "requested_by"), [(audit.Actor.user("ana"), "ana"), (audit.Actor.api_key("a-key"), None)]
)
def test_a_run_is_started_for_the_user_who_asks(
    monkeypatch: pytest.MonkeyPatch, actor: audit.Actor, requested_by: str | None
) -> None:
    started: list[tuple[uuid.UUID, str | None]] = []

    async def record(*_: object, **__: object) -> None: ...

    async def start(_: TenantContext, __: RunRequest, place: RunPlace, user: str | None) -> uuid.UUID:
        started.append((place.run_id, user))
        return place.run_id

    async def in_place(_: object, __: object, run_id: uuid.UUID, caps: RunCaps, start: Any, **___: object) -> None:
        await start(RunPlace(run_id, caps.series_per_run))

    monkeypatch.setattr(audit, "record", record)
    monkeypatch.setattr(run_requests, "start_in_place", in_place)
    acme, run_id = TenantContext(uuid.uuid4()), uuid.uuid4()
    nothing: Any = object()  # the connection and the snapshot, which go through
    asked: Any = run_requests.request_run(nothing, start, acme, REQUEST, run_id, nothing, RunCaps(1, 1), actor=actor)

    asyncio.run(asked)
    assert started == [(run_id, requested_by)]


def test_a_run_started_before_the_segments_goes_on_without_them() -> None:
    """Its input has no `segments`, and its grant no time for them (#111)."""
    default = {field.name: field.default for field in fields(RunInput)}["segments"]
    assert default is False
    assert RUN_BUDGET > COMPUTE_WINDOW + SEGMENT_WINDOW
