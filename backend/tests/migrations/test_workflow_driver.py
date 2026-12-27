"""The workflow driver (workflow.py) names the step and the run when the workflow breaks (#152). No stack: a fake
API answers every step until the one under test fails."""

from __future__ import annotations

import asyncio
import urllib.error
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import workflow
from workflow import Target, WorkflowStepFailed, drive

EXTRACT = b'"D2_FILIAL","D2_COD","D2_EMISSAO","D2_QUANT"\n"L001","SKU1","20261123",5\n'
IDS = {"upload": "u-1", "batch": "b-1", "snapshot": "s-1", "run": "r-1", "export": "e-1"}


def fake_api(failing: tuple[str, str] | None) -> httpx.MockTransport:
    """Answers each step of the workflow; `failing` (method, path prefix) answers 500 instead."""

    def handle(request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if failing is not None and method == failing[0] and path.startswith(failing[1]):
            return httpx.Response(500, json={"code": "internal_error"})
        routes: dict[tuple[str, str], tuple[int, Any]] = {
            ("POST", "/v1/uploads"): (201, {"upload_id": IDS["upload"], "url": "http://lake/u", "headers": {}}),
            ("POST", f"/v1/uploads/{IDS['upload']}:complete"): (202, {}),
            ("GET", f"/v1/uploads/{IDS['upload']}"): (200, {"status": "inspected"}),
            ("PUT", f"/v1/uploads/{IDS['upload']}/mappings/demand_history"): (200, {}),
            ("POST", f"/v1/uploads/{IDS['upload']}:ingest"): (202, {"id": IDS["batch"]}),
            ("GET", f"/v1/batches/{IDS['batch']}"): (200, {"status": "committed", "snapshot_id": IDS["snapshot"]}),
            ("POST", "/v1/forecast-runs"): (202, {"id": IDS["run"]}),
            ("GET", f"/v1/forecast-runs/{IDS['run']}"): (200, {"status": "completed"}),
            ("POST", f"/v1/forecast-runs/{IDS['run']}/exports"): (202, {"id": IDS["export"]}),
            ("GET", f"/v1/exports/{IDS['export']}"): (200, {"status": "ready", "rows": 1, "bytes": 4}),
            ("GET", f"/v1/exports/{IDS['export']}/download"): (307, None),
        }
        status, body = routes.get((method, path), (404, {"code": "not_found"}))
        headers = {"location": "http://lake/file"} if status == 307 else {}
        return httpx.Response(status, json=body, headers=headers)

    return httpx.MockTransport(handle)


def answering(method: str, path: str, answer: dict[str, Any] | Exception) -> httpx.MockTransport:
    """The fake API, except that this request gets `answer`, or no answer when it is an error."""
    inner = fake_api(None)

    def handle(request: httpx.Request) -> httpx.Response:
        if (request.method, request.url.path) != (method, path):
            return inner.handle_request(request)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, json=answer)

    return httpx.MockTransport(handle)


def stored(method: str, url: str, address: str | None, *_: Any, **__: Any) -> tuple[int, bytes]:  # noqa: ANN401
    return 200, (b"h\nr\n" if method == "GET" else b"")


def run_against(
    api: httpx.MockTransport, monkeypatch: pytest.MonkeyPatch, storage: Callable[..., tuple[int, bytes]] = stored
) -> workflow.Outcome:
    monkeypatch.setattr(workflow, "_storage", storage)

    async def go() -> workflow.Outcome:
        async with httpx.AsyncClient(transport=api, base_url="http://api") as http:
            return await drive(Target(http, {}, step_seconds=2), EXTRACT)

    return asyncio.run(go())


def test_every_step_runs_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = run_against(fake_api(None), monkeypatch)

    assert list(outcome.seconds) == list(workflow.STEPS)
    assert (outcome.run_id, outcome.holdout_rows, outcome.forecast_rows) == ("r-1", 1, 1)


def test_a_failing_step_names_itself_and_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(WorkflowStepFailed) as failed:
        run_against(fake_api(("POST", f"/v1/forecast-runs/{IDS['run']}/exports")), monkeypatch)

    assert failed.value.step == "holdout"
    assert failed.value.where["run"] == IDS["run"]
    assert "step holdout failed" in str(failed.value) and f"run {IDS['run']}" in str(failed.value)
    assert "500 internal_error" in str(failed.value)


def test_a_step_before_the_run_names_the_upload_and_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(WorkflowStepFailed) as failed:
        run_against(fake_api(("POST", "/v1/forecast-runs")), monkeypatch)

    message = str(failed.value)
    assert failed.value.step == "run" and "run" not in failed.value.where
    assert f"upload {IDS['upload']}" in message and f"batch {IDS['batch']}" in message


def test_a_step_that_never_finishes_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    api = answering("GET", f"/v1/forecast-runs/{IDS['run']}", {"status": "running"})

    with pytest.raises(WorkflowStepFailed, match=r"step run failed .*run r-1.*not done after 2 s \(status running\)"):
        run_against(api, monkeypatch)


def test_a_failed_run_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    api = answering("GET", f"/v1/forecast-runs/{IDS['run']}", {"status": "failed", "error_code": "history_too_short"})

    with pytest.raises(WorkflowStepFailed, match=r"step run failed .*run r-1.*the run is failed \(history_too_short\)"):
        run_against(api, monkeypatch)


def test_a_connection_that_drops_names_the_step_and_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    api = answering("GET", f"/v1/forecast-runs/{IDS['run']}", httpx.ConnectError("connection refused"))

    with pytest.raises(WorkflowStepFailed, match=r"step run failed .*run r-1.*ConnectError: connection refused") as failed:
        run_against(api, monkeypatch)

    assert isinstance(failed.value.__cause__, httpx.ConnectError)


def test_an_unexpected_answer_names_the_step_and_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    api = answering("GET", f"/v1/exports/{IDS['export']}", {})

    with pytest.raises(WorkflowStepFailed, match=r"step holdout failed .*run r-1.*KeyError: 'status'"):
        run_against(api, monkeypatch)


def test_a_storage_that_does_not_answer_names_the_step_and_the_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    def storage(*_: Any, **__: Any) -> tuple[int, bytes]:  # noqa: ANN401
        raise urllib.error.URLError("timed out")

    with pytest.raises(WorkflowStepFailed, match=r"step upload failed \(upload u-1\): URLError: .*timed out"):
        run_against(fake_api(None), monkeypatch, storage)
