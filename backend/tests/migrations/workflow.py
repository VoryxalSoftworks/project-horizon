"""The forecasting workflow end to end through the HTTP API (#152): a synthetic ERP sales extract (SD2) is uploaded,
ingested into a snapshot, forecast, and exported (holdout report and forecast).

The same driver runs in two places:
- `test_workflow.py`: the app in process, against the CI services, with in-process workers;
- the CI `preview` job: the built API and worker images in a kind cluster, from the runner, with a real access
  token (`python tests/migrations/workflow.py --api-url ... --token-file ...`).

Each step has a name and a deadline. A step that fails for any reason, a dropped connection included, raises
`WorkflowStepFailed`, whose message names the step and the run (or, before the run exists, the upload and batch), so a
red check says where the workflow broke.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

STEPS = ("upload", "ingest", "snapshot", "run", "holdout", "export", "download")
CSV = "text/csv"

# The SD2 extract's columns (horizon.synthetic.erp_export) mapped to demand history, by week.
SD2_MAPPING: dict[str, Any] = {
    "columns": {
        "period_start": "D2_EMISSAO",
        "item_code": "D2_COD",
        "location_code": "D2_FILIAL",
        "customer_code": "D2_CLIENTE",
        "channel_code": "D2_XCANAL",
        "quantity": "D2_QUANT",
        "value": "D2_TOTAL",
    },
    "constants": {"observation_state": "observed"},
    "options": {"date_format": "%Y%m%d"},
    "grain": {"keys": ["item_code", "location_code", "customer_code", "channel_code"], "bucket": "week"},
}
# Small, so the run takes seconds: a 4-week horizon, 3 rolling origins and the holdout.
HORIZON = 4
BACKTEST = {"horizon": 4, "step": 4, "decision_lag": [2, 3], "origins": 3}


class WorkflowStepFailed(AssertionError):
    def __init__(self, step: str, where: Mapping[str, str], why: str) -> None:
        ids = ", ".join(f"{name} {value}" for name, value in where.items()) or "nothing created yet"
        super().__init__(f"step {step} failed ({ids}): {why}")
        self.step = step
        self.where = dict(where)


@dataclass
class Target:
    """Where the API is and how to reach it."""

    http: httpx.AsyncClient  # base URL of the API's root, so paths start with /v1
    headers: Mapping[str, str]  # the caller: a bearer token, or the tests' identity headers
    # host:port to reach the storage at, keeping the pre-signed URL's host in the `Host` header that its signature
    # covers: the URL names the storage as the cluster sees it, the runner reaches it here. None: the URL's own.
    storage_address: str | None = None
    step_seconds: float = 90.0


@dataclass
class Outcome:
    upload_id: str = ""
    batch_id: str = ""
    snapshot_id: str = ""
    run_id: str = ""
    holdout_rows: int = 0
    forecast_rows: int = 0
    seconds: dict[str, float] = field(default_factory=dict)


def _storage(
    method: str, url: str, address: str | None, body: bytes | None = None, headers: Mapping[str, str] | None = None
) -> tuple[int, bytes]:
    """A request to a pre-signed URL, sent to `address` when given, with the URL's host kept in `Host`."""
    sent = dict(headers or {})
    parts = urllib.parse.urlsplit(url)
    if address is not None:
        sent["Host"] = parts.netloc
        url = urllib.parse.urlunsplit((parts.scheme, address, parts.path, parts.query, ""))
    request = urllib.request.Request(url, data=body, method=method, headers=sent)  # noqa: S310 - the API's link
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - the API's link
            return int(response.status), bytes(response.read())
    except urllib.error.HTTPError as error:
        return error.code, b""


def as_of_after(extract: bytes) -> date:
    """The Monday after the extract's last week: the run forecasts from there."""
    rows = csv.DictReader(io.StringIO(extract.decode()))
    last = max(datetime.strptime(row["D2_EMISSAO"], "%Y%m%d").date() for row in rows)
    return last - timedelta(days=last.weekday()) + timedelta(weeks=1)


async def drive(target: Target, extract: bytes) -> Outcome:
    """Run the workflow; raise `WorkflowStepFailed` at the first step that does not finish."""
    outcome = Outcome()
    where: dict[str, str] = {}

    async def call(step: str, method: str, path: str, expect: int, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        response = await target.http.request(method, path, headers=dict(target.headers), **kwargs)
        if response.status_code != expect:
            code = _code(response)
            raise WorkflowStepFailed(step, where, f"{method} {path} answered {response.status_code} {code}")
        return response

    async def poll(
        step: str, path: str, done: Callable[[dict[str, Any]], bool], *, missing_ok: bool = False
    ) -> dict[str, Any]:
        deadline = time.monotonic() + target.step_seconds
        last = "no answer"
        while time.monotonic() < deadline:
            response = await target.http.get(path, headers=dict(target.headers))
            if response.status_code == 200:
                body: dict[str, Any] = response.json()
                if done(body):
                    return body
                last = f"status {body.get('status')}"
            elif missing_ok and response.status_code == 404:
                last = "not registered: 404"
            else:
                raise WorkflowStepFailed(step, where, f"GET {path} answered {response.status_code} {_code(response)}")
            await asyncio.sleep(0.5)
        raise WorkflowStepFailed(step, where, f"not done after {target.step_seconds:.0f} s ({last})")

    async def timed(step: str, work: Callable[[], Awaitable[None]]) -> None:
        started = time.monotonic()
        try:
            await work()
        except WorkflowStepFailed:
            raise
        except Exception as error:  # no answer (refused, reset, timed out), or one without what the step reads
            raise WorkflowStepFailed(step, where, f"{type(error).__name__}: {error}") from error
        outcome.seconds[step] = round(time.monotonic() - started, 1)

    async def upload() -> None:
        body = {"filename": "SD2.csv", "content_type": CSV, "size": len(extract)}
        ticket = (await call("upload", "POST", "/v1/uploads", 201, json=body)).json()
        outcome.upload_id = where["upload"] = ticket["upload_id"]
        status, _ = await asyncio.to_thread(
            _storage, "PUT", ticket["url"], target.storage_address, extract, ticket["headers"]
        )
        if status != 200:
            raise WorkflowStepFailed("upload", where, f"the file PUT answered {status}")
        await call("upload", "POST", f"/v1/uploads/{outcome.upload_id}:complete", 202)
        found = await poll("upload", f"/v1/uploads/{outcome.upload_id}", lambda u: u["status"] != "awaiting_file")
        if found["status"] != "inspected":
            raise WorkflowStepFailed("upload", where, f"the upload is {found['status']}")

    async def ingest() -> None:
        path = f"/v1/uploads/{outcome.upload_id}"
        await call("ingest", "PUT", f"{path}/mappings/demand_history", 200, json=SD2_MAPPING)
        batch = (await call("ingest", "POST", f"{path}:ingest", 202, json={"dataset": "demand_history"})).json()
        outcome.batch_id = where["batch"] = batch["id"]
        passing = ("staging", "staged", "validated")
        found = await poll("ingest", f"/v1/batches/{outcome.batch_id}", lambda b: b["status"] not in passing)
        if found["status"] != "committed":
            raise WorkflowStepFailed("ingest", where, f"the batch is {found['status']}")

    async def snapshot() -> None:
        found = await poll("snapshot", f"/v1/batches/{outcome.batch_id}", lambda b: b.get("snapshot_id") is not None)
        outcome.snapshot_id = where["snapshot"] = found["snapshot_id"]

    async def run() -> None:
        body = {
            "snapshot_id": outcome.snapshot_id,
            "scope": "default",
            "as_of": as_of_after(extract).isoformat(),
            "horizon": HORIZON,
            "window": 104,
            "backtest": BACKTEST,
        }
        started = (await call("run", "POST", "/v1/forecast-runs", 202, json=body)).json()
        outcome.run_id = where["run"] = started["id"]
        found = await poll(
            "run", f"/v1/forecast-runs/{outcome.run_id}", lambda r: r["status"] != "running", missing_ok=True
        )
        if found["status"] != "completed":
            raise WorkflowStepFailed("run", where, f"the run is {found['status']} ({found.get('error_code')})")

    async def exported(step: str, kind: str) -> bytes:
        body = {"kind": kind, "format": "csv"}
        made = (await call(step, "POST", f"/v1/forecast-runs/{outcome.run_id}/exports", 202, json=body)).json()
        where[f"{kind} export"] = made["id"]
        found = await poll(step, f"/v1/exports/{made['id']}", lambda e: e["status"] != "queued")
        if found["status"] != "ready":
            raise WorkflowStepFailed(step, where, f"the export is {found['status']} ({found.get('error_code')})")
        link = await call(step, "GET", f"/v1/exports/{made['id']}/download", 307)
        status, file = await asyncio.to_thread(_storage, "GET", link.headers["location"], target.storage_address)
        if status != 200 or found["rows"] is None or len(file) != found["bytes"]:
            raise WorkflowStepFailed(step, where, "the downloaded file is not the export's")
        return file

    async def holdout() -> None:
        outcome.holdout_rows = _rows(await exported("holdout", "holdout"))
        if outcome.holdout_rows == 0:
            raise WorkflowStepFailed("holdout", where, "the holdout report is empty")

    async def export() -> None:
        outcome.forecast_rows = _rows(await exported("export", "forecast"))
        if outcome.forecast_rows == 0:
            raise WorkflowStepFailed("export", where, "the forecast export is empty")

    async def download() -> None:
        # Each export was downloaded by its step; this one asks again, as a planner would, and checks the link.
        export_id = where["forecast export"]
        await call("download", "GET", f"/v1/exports/{export_id}/download", 307)

    for step, work in zip(STEPS, (upload, ingest, snapshot, run, holdout, export, download), strict=True):
        await timed(step, work)
    return outcome


def _code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("code", ""))
    except ValueError:
        return ""


def _rows(file: bytes) -> int:
    return max(len(file.decode("utf-8-sig").splitlines()) - 1, 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the forecasting workflow against a deployed API.")
    parser.add_argument("--api-url", required=True, help="the API's root, e.g. http://127.0.0.1:18080")
    parser.add_argument("--token-file", type=Path, required=True, help="a file holding a bearer access token")
    parser.add_argument("--extract", type=Path, required=True, help="the SD2 sales extract (CSV)")
    parser.add_argument(
        "--storage-address", help="host:port to reach the storage at (uploads and downloads), keeping the URL's host"
    )
    arguments = parser.parse_args(argv)

    async def go() -> Outcome:
        token = arguments.token_file.read_text().strip()
        caller = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(base_url=arguments.api_url, timeout=30) as http:
            target = Target(http, caller, arguments.storage_address)
            return await drive(target, arguments.extract.read_bytes())

    try:
        outcome = asyncio.run(go())
    except WorkflowStepFailed as failure:
        print(f"workflow failed: {failure}", file=sys.stderr)
        return 1
    print(f"workflow passed: run {outcome.run_id}, step seconds {outcome.seconds}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
