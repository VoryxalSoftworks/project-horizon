"""A run asked for through the API (#152) becomes the same manifest as one built from the run settings, and its
request survives the trip through the workflow's input."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from horizon.ml.backtest import BacktestSettings
from horizon.modules.forecasting.application.runs import RunSettings, manifest_of
from horizon.modules.forecasting.domain.runs import RunRequest
from horizon.modules.forecasting.workflows.run_input import parse_request, request_json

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


@pytest.mark.parametrize(
    "change",
    [{"scope": "Bad Scope"}, {"horizon": 0}, {"origins": 0}, {"decision_lag": (3, 9)}, {"decision_lag": (3, 2)}],
)
def test_a_request_that_cannot_make_a_run_is_refused(change: dict[str, object]) -> None:
    fields = {**{name: getattr(REQUEST, name) for name in RunRequest.__dataclass_fields__}, **change}
    with pytest.raises(ValueError):  # noqa: PT011 - the domain's validation
        RunRequest(**fields)  # type: ignore[arg-type]
