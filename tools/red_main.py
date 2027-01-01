"""A workflow that is red on `main` has one open issue until it is green again (issue #652).

Run by .github/workflows/red-main.yml each time one of the workflows it watches ends on `main`:

    GITHUB_TOKEN=... GITHUB_REPOSITORY=owner/name WORKFLOW_ID=1 RUN_ID=2 python tools/red_main.py

It decides from the workflow's latest runs, whichever run started it, so an event that was lost or came late does no harm:
    the newest run is red, no issue is open    opens one, with the failed jobs, the commit and the run
    the newest run is red, an issue is open    one comment for each red run that the issue does not have yet
    the newest run is green, an issue is open  says so there and closes it
A cancelled run counts as red: that is how a job over its time limit ends, and nothing else cancels a run on `main`.

The issue reports a state and closes by itself, so it is no work item (`kind:work`): no milestone, no roadmap entry. Its
fix gets one. Names that come from a run are only ever text in the issue. Anybody can open an issue in a public
repository, so only the robot's own counts as the alert.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "workbot"))

import workbot  # noqa: E402

ROBOT = "github-actions[bot]"
LABEL = "bug"
# CodeQL's default setup starts on a push too, and calls its event `dynamic`. A run by hand on `main` proves as much.
EVENTS = ("push", "dynamic", "workflow_dispatch")
GREEN = ("success",)
RED = ("failure", "timed_out", "startup_failure", "cancelled")
LATEST = 100  # runs looked at: a page of GitHub's API


def plain(text: object) -> str:
    """A name from a run as code, so that nothing in it is a mention, a link, markup or one of the markers below."""
    return f"`{re.sub(r'[`<>\s]+', ' ', str(text)).strip()[:100] or '?'}`"


def of_main(run: dict, repo: str) -> bool:
    """A fork's branch may be called `main` too."""
    return (run["head_branch"] == "main" and run["event"] in EVENTS
            and (run.get("head_repository") or {}).get("full_name") == repo)


def latest_runs(gh: Any, workflow_id: int, run_id: int) -> list[dict]:
    """The runs on `main` that ended red or green, newest first. The list can lag behind the run that has just ended."""
    listed = gh.get(f"{gh.r}/actions/workflows/{workflow_id}/runs?branch=main&status=completed&per_page={LATEST}")
    runs = {run["id"]: run for run in [*listed["workflow_runs"], gh.get(f"{gh.r}/actions/runs/{run_id}")]}
    ended = [run for run in runs.values() if of_main(run, gh.repo) and run["workflow_id"] == workflow_id
             and run["conclusion"] in (*GREEN, *RED)]
    return sorted(ended, key=lambda run: run["run_number"], reverse=True)


def red_runs(runs: list[dict]) -> list[dict]:
    """Those since the last green one, newest first."""
    streak = []
    for run in runs:
        if run["conclusion"] in GREEN:
            break
        streak.append(run)
    return streak


def marker(workflow_id: int) -> str:
    return f"<!-- red-main:{workflow_id} -->"


def seen(run: dict) -> str:
    return f"<!-- red-run:{run['id']} -->"


def alerts(gh: Any, workflow_id: int) -> list[dict]:
    issues = gh.paginate(f"{gh.r}/issues?state=open&creator={ROBOT.replace('[', '%5B').replace(']', '%5D')}")
    return sorted((issue for issue in issues if "pull_request" not in issue and issue["user"]["login"] == ROBOT
                   and marker(workflow_id) in (issue.get("body") or "")), key=lambda issue: issue["number"])


def where(run: dict) -> str:
    return f"commit {run['head_sha']}, [run {run['id']}]({run['html_url']})"


def report(gh: Any, run: dict) -> str:
    jobs = [job for job in gh.paginate(f"{gh.r}/actions/runs/{run['id']}/jobs?filter=latest") if job["conclusion"] in RED]
    failed = [f"- {plain(job['name'])}: {job['conclusion'].replace('_', ' ')}" for job in jobs]
    return "\n".join([f"Red on {where(run)}. Jobs that failed:", "",
                      *(failed or [f"- none: the run ended as {run['conclusion'].replace('_', ' ')}"])])


def keep(gh: Any, workflow_id: int, run_id: int) -> str:
    """Brings the workflow's issue in line with its latest runs, and says what was done."""
    runs = latest_runs(gh, workflow_id, run_id)
    if not runs:
        return "no run on main has ended red or green"
    found, red = alerts(gh, workflow_id), red_runs(runs)
    if not red:
        for issue in found:
            gh.comment(issue["number"], f"Green again on {where(runs[0])}.")
            gh.patch(f"{gh.r}/issues/{issue['number']}", {"state": "closed", "state_reason": "completed"})
        return f"green; closed {[issue['number'] for issue in found]}"
    if not found:
        name = plain(gh.get(f"{gh.r}/actions/workflows/{workflow_id}")["name"])  # a CodeQL run is called "Push on main"
        since = f"\n\nIt is red since {where(red[-1])}." if len(red) > 1 else ""
        if len(red) > 1 and len(red) == len(runs):
            since = f"\n\nIts last {len(red)} runs on `main` were all red. The oldest of them: {where(red[-1])}."
        body = (
            f"{report(gh, red[0])}{since}\n\n"
            "Later failures of this workflow are added here as comments. This issue closes by itself when the workflow "
            "passes on `main`. It is not a work item: file one for the fix.\n\n"
            f"{marker(workflow_id)}\n" + "\n".join(seen(run) for run in red)
        )
        issue = gh.post(f"{gh.r}/issues", {"title": f"main is red: {name.strip('`')}", "body": body, "labels": [LABEL]})
        return f"red; opened {issue['number']}"
    issue = found[0]
    known = "\n".join([issue["body"], *(comment["body"] or "" for comment in gh.comments(issue["number"])
                                        if comment["user"]["login"] == ROBOT)])
    new = [run for run in reversed(red) if seen(run) not in known]
    for run in new:
        gh.comment(issue["number"], f"{report(gh, run)}\n\n{seen(run)}")
    return f"red; {len(new)} run(s) added to {issue['number']}"


def main() -> int:
    gh = workbot.GitHub(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPOSITORY"])
    print(keep(gh, int(os.environ["WORKFLOW_ID"]), int(os.environ["RUN_ID"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
