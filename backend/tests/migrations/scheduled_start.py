"""A scheduled start on the deployed scheduler (#279), for the CI `preview` job (infra/scripts/preview-workflow.sh):

- `save`: schedules the scope that the workflow check (`workflow.py`) published a run of, daily, at the next minute
  that is at least 20 seconds away, through the API. Prints the id of the run that will start then;
- `wait`: waits until the API shows that run, which only the scheduler can have started.

    python tests/migrations/scheduled_start.py save --api-url ... --token-file ... --tenant ID > run
    python tests/migrations/scheduled_start.py wait --api-url ... --token-file ... --run "$(cat run)"
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx

from horizon.modules.forecasting.domain.schedules import scheduled_run_id

SCOPE = "default"  # the workflow check's
WAIT_SECONDS = 180.0  # the due time (80 s at most), a tick (30 s) and the run's first step


def next_due(now: datetime) -> datetime:
    """The first full minute that is 20 s or more after `now`, since a schedule's time has no seconds: time to stop a
    replica first, and little to wait for."""
    return (now + timedelta(seconds=79)).replace(second=0, microsecond=0)


def save(http: httpx.Client, tenant: UUID) -> UUID:
    due = next_due(datetime.now(UTC))
    body = {"every": "daily", "time": due.strftime("%H:%M"), "time_zone": "UTC"}
    http.put(f"/v1/forecast-schedules/{SCOPE}", json=body).raise_for_status()
    return scheduled_run_id(tenant, SCOPE, due)


def wait(http: httpx.Client, run: UUID) -> str:
    """The run's status, once it is there."""
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        response = http.get(f"/v1/forecast-runs/{run}")
        if response.status_code == 200:
            return str(response.json()["status"])
        if response.status_code != 404:
            response.raise_for_status()
        time.sleep(1)
    raise TimeoutError(f"the scheduler did not start run {run} in {WAIT_SECONDS:.0f} s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a scheduled start against a deployed API and scheduler.")
    parser.add_argument("step", choices=("save", "wait"))
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--token-file", type=Path, required=True, help="a file holding a bearer access token")
    parser.add_argument("--tenant", type=UUID, help="the token's tenant (save)")
    parser.add_argument("--run", type=UUID, help="the run that `save` printed (wait)")
    arguments = parser.parse_args(argv)
    headers = {"Authorization": f"Bearer {arguments.token_file.read_text().strip()}"}
    with httpx.Client(base_url=arguments.api_url, headers=headers, timeout=30) as http:
        try:
            if arguments.step == "save":
                print(save(http, arguments.tenant))
            else:
                print(f"scheduled start passed: run {arguments.run} is {wait(http, arguments.run)}")
        except (httpx.HTTPError, TimeoutError) as error:
            print(f"scheduled start failed: {error}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
