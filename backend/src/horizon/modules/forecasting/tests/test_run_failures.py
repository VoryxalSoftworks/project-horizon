"""Why a run fails, and which requests can never make one (issue #434)."""

from __future__ import annotations

import re
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from temporalio.exceptions import ActivityError, ApplicationError, RetryState, TimeoutError, TimeoutType

from horizon.core.canonical.contracts import Bucket
from horizon.ml.backtest import BacktestSettings
from horizon.ml.panel import complete_periods
from horizon.modules.forecasting.domain.errors import InvalidRunRequest
from horizon.modules.forecasting.domain.runs import RUN_LIFETIME, RunFailure, RunRecord, RunRequest, RunStatus
from horizon.modules.forecasting.workflows.forecast_run import END_RETRY, failure_of
from horizon.modules.forecasting.workflows.run_input import END_WINDOW, RUN_BUDGET

AS_OF = date(2026, 12, 24)  # a Thursday
NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
REQUEST = RunRequest(
    scope="default",
    snapshot_id=uuid.uuid4(),
    as_of=AS_OF,
    horizon=4,
    window=20,
    backtest_horizon=4,
    step=3,
    decision_lag=(2, 3),
    origins=3,
)
RUN = RunRecord(
    id=uuid.uuid4(),
    scope="default",
    snapshot_id=uuid.uuid4(),
    as_of=AS_OF,
    horizon=4,
    configuration={},
    configuration_sha256="a" * 64,
    code_version="x",
    status=RunStatus.RUNNING,
    output_manifest_sha256=None,
    created_at=NOW,
    finished_at=None,
)


def failed_with(cause: BaseException | None) -> ActivityError:
    error = ActivityError(
        "failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="w",
        activity_type="forecasting.compute",
        activity_id="1",
        retry_state=RetryState.NON_RETRYABLE_FAILURE,
    )
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("code", ["history_too_short", "run_inputs_changed", "run_outputs_invalid"])
def test_the_modules_own_error_is_the_reason(code: str) -> None:
    assert failure_of(failed_with(ApplicationError("x", type=code, non_retryable=True))) == code


@pytest.mark.parametrize(
    "cause",
    [
        ApplicationError("item ACME-1 in s3://lake/tenant=1", type="ValueError"),
        ApplicationError("x", type="history_too_short"),  # tried again until it gave up: not a verdict
        ApplicationError("x", type="invalid_grain", non_retryable=True),  # another module's code
        ApplicationError("x", type="run_lost", non_retryable=True),  # no step says so
        RuntimeError("/srv/app/secret.py"),
        None,
    ],
)
def test_anything_else_is_a_general_failure_that_says_nothing_of_it(cause: BaseException | None) -> None:
    assert failure_of(failed_with(cause)) == "run_failed"


@pytest.mark.parametrize("kind", list(TimeoutType))
def test_a_step_out_of_time_says_so(kind: TimeoutType) -> None:
    timeout = TimeoutError("timed out", type=kind, last_heartbeat_details=[])
    assert failure_of(failed_with(timeout)) == "run_timed_out"


def test_a_run_has_failed_once_nobody_can_end_it() -> None:
    assert RUN_LIFETIME == RUN_BUDGET  # its grant's: until then a worker may still end it
    assert RUN.seen_at(NOW + RUN_LIFETIME) is RUN
    lost = RUN.seen_at(NOW + RUN_LIFETIME + timedelta(seconds=1))
    assert (lost.status, lost.error_code) == (RunStatus.FAILED, RunFailure.LOST)
    for status in (RunStatus.COMPLETED, RunStatus.CANCELLED, RunStatus.FAILED):
        ended = replace(RUN, status=status)
        assert ended.seen_at(NOW + timedelta(days=400)) is ended  # a failure of before #434 keeps no reason


def test_every_reason_is_a_code_the_database_takes() -> None:
    assert all(re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason) for reason in RunFailure)


@pytest.mark.parametrize(("horizon", "step", "origins"), [(4, 3, 3), (13, 13, 4), (13, 13, 1), (3, 1, 6), (1, 1, 1)])
def test_the_least_window_is_the_backtests_own(horizon: int, step: int, origins: int) -> None:
    settings = BacktestSettings(horizon=horizon, step=step, decision_lag=(1, 1), origins=origins)
    asked = replace(REQUEST, backtest_horizon=horizon, step=step, origins=origins, decision_lag=(1, 1))
    settings.rolling_cuts(asked.least_window)
    with pytest.raises(ValueError, match="need a history"):
        settings.rolling_cuts(asked.least_window - 1)


def test_a_window_that_does_not_hold_the_backtest_is_refused() -> None:
    data = [(date(2020, 1, 6), date(2026, 12, 14))]
    replace(REQUEST, window=REQUEST.least_window).check_history("week", data)
    with pytest.raises(InvalidRunRequest):
        replace(REQUEST, window=REQUEST.least_window - 1).check_history("week", data)


@pytest.mark.parametrize("bucket", ["day", "week", "month"])
def test_data_with_no_period_in_the_window_is_refused(bucket: Bucket) -> None:
    periods = [date.fromisoformat(str(day)) for day in complete_periods(bucket, AS_OF, REQUEST.window + 1)]
    outside, first, last = periods[0], periods[1], periods[-1]
    for day in (first, last):
        REQUEST.check_history(bucket, [(day, day)])
    REQUEST.check_history(bucket, [(date(2000, 1, 3), outside), (date(2000, 1, 3), AS_OF)])  # one part spans it
    for data in ([], [(outside, outside)], [(AS_OF, AS_OF)], [(date(2000, 1, 3), outside), (AS_OF, date(2027, 3, 1))]):
        with pytest.raises(InvalidRunRequest):
            REQUEST.check_history(bucket, data)


def test_the_step_that_frees_a_place_outlasts_a_short_outage() -> None:
    """Ten attempts end after about four minutes; a run that nobody marked holds its tenant's place for hours (#284)."""
    assert END_RETRY.maximum_attempts == 0  # as often as the window holds
    assert timedelta(hours=1) <= END_WINDOW < RUN_LIFETIME
