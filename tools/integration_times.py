"""Write backend/tests/integration_times.json from runs of `ci`: how long each slow integration test file takes, by
which `pytest --part` divides the suite (development-workflow §5). Needs `gh`, signed in.

    uv run --project backend tools/integration_times.py <run id> [<run id> ...]

Give three runs or more: one runner can take nearly twice as long as another, and each file gets its middle time.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from statistics import median

TIMES = Path(__file__).resolve().parents[1] / "backend" / "tests" / "integration_times.json"
SLOW = 20.0  # seconds; a faster file needs no entry
_LINE = re.compile(r"\s(\d+\.\d+)s (?:call|setup|teardown)\s+\S*?([^/\s]+\.py)::")


def seconds_by_file(lines: Iterable[str]) -> dict[str, int]:
    """The slow files of pytest's `--durations` lines."""
    total: dict[str, float] = defaultdict(float)
    for line in lines:
        if found := _LINE.search(line):
            total[found[2]] += float(found[1])
    return {name: round(seconds) for name, seconds in total.items() if seconds >= SLOW}


def middle(runs: list[dict[str, int]]) -> dict[str, int]:
    """Each file's middle time over the runs that have it, the slowest first."""
    names = {name for run in runs for name in run}
    times = {name: round(median(run[name] for run in runs if name in run)) for name in names}
    return dict(sorted(times.items(), key=lambda one: (-one[1], one[0])))


def job_logs(run: str) -> list[str]:
    """The log lines of the integration jobs of a run, all of which must have passed."""
    listed = _gh("run", "view", run, "--json", "jobs")
    jobs = [job for job in json.loads(listed)["jobs"] if job["name"].startswith("integration (")]
    if not jobs or any(job["conclusion"] != "success" for job in jobs):
        raise SystemExit("the run has no integration jobs, or one did not pass: its times are not whole")
    return [line for job in jobs for line in _gh("run", "view", "--job", str(job["databaseId"]), "--log").splitlines()]


def _gh(*arguments: str) -> str:
    return subprocess.run(["gh", *arguments], check=True, capture_output=True, encoding="utf-8").stdout


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    times = middle([seconds_by_file(job_logs(run)) for run in sys.argv[1:]])
    if not times:
        raise SystemExit("no times in the logs")
    TIMES.write_text(json.dumps(times, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(times)} files, {sum(times.values())} s: {TIMES}")


if __name__ == "__main__":
    main()
