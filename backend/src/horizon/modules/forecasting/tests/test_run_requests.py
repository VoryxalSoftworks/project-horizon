"""A run asked for through the API (#152) becomes the same manifest as one built from the run settings, and its
request survives the trip through the workflow's input."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import fields, replace
from datetime import date
from typing import Any

import pytest

from horizon.core.tenancy import TenantContext
from horizon.ml.backtest import BacktestSettings
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.application import run_requests
from horizon.modules.forecasting.application.runs import RunSettings, manifest_of
from horizon.modules.forecasting.domain.runs import Pin, RunRequest, Stability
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
    manifest = manifest_of(REQUEST)
    settings = RunSettings(window=104, backtest=BacktestSettings(horizon=4, step=4, decision_lag=(2, 3), origins=3))

    assert (manifest.scope, manifest.snapshot_id, manifest.as_of, manifest.horizon) == (
        "default",
        REQUEST.snapshot_id,
        date(2026, 11, 30),
        4,
    )
    assert dict(manifest.configuration) == settings.configuration()


def test_a_request_survives_the_workflow_input() -> None:
    assert parse_request(request_json(REQUEST)) == REQUEST


def test_a_request_keeps_its_inventory_snapshot() -> None:
    asked = replace(REQUEST, inventory_snapshot_id=uuid.uuid4())
    manifest = manifest_of(asked)
    assert parse_request(request_json(asked)) == asked
    assert parse_manifest(manifest_json(manifest)) == manifest
    assert manifest.inventory_snapshot_id == asked.inventory_snapshot_id


def test_a_request_keeps_its_pins_and_the_run_it_is_compared_with() -> None:
    pins = (Pin(model="ets", item_code="A", channel_code="web"),)
    asked = replace(REQUEST, pins=pins, previous_run_id=uuid.uuid4())
    assert parse_request(request_json(asked)) == asked
    manifest = manifest_of(asked)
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
    assert set(json.loads(manifest_json(manifest_of(asked)))) == {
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
    async def record(*_: object, **__: object) -> None: ...

    async def start(_: TenantContext, __: RunRequest, run_id: uuid.UUID, user: str | None) -> uuid.UUID:
        assert user == requested_by
        return run_id

    monkeypatch.setattr(audit, "record", record)
    acme, run_id, connection = TenantContext(uuid.uuid4()), uuid.uuid4(), object()
    asked: Any = run_requests.request_run(connection, start, acme, REQUEST, run_id, actor=actor)  # type: ignore[arg-type]

    assert asyncio.run(asked) == run_id


def test_a_run_started_before_the_segments_goes_on_without_them() -> None:
    """Its input has no `segments`, and its grant no time for them (#111)."""
    default = {field.name: field.default for field in fields(RunInput)}["segments"]
    assert default is False
    assert RUN_BUDGET > COMPUTE_WINDOW + SEGMENT_WINDOW
