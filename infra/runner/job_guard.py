"""Refuse a job that is not for this runner, before its containers and steps start (issues #331 and #345).

No runner on a person's PC works for a public repository: strangers can open pull requests there, and a pull request can
edit `runs-on`.

A runner labelled `horizon-ci-<login>` works only for pull requests that <login> opened from a branch of this
repository. The label alone does not ensure that: anyone who can push a branch can edit `runs-on`. This reads the
event GitHub sent with the job, which a workflow cannot change. Runners of the shared pools set no
HORIZON_PR_AUTHOR and take any job of the private repository. A workflow's `env` does not reach this hook: the runner starts it with its own
environment (JobHookProvider.cs in actions/runner).

A failing hook is not enough: GitHub still runs the steps marked `if: always()`. So a refusal also ends the process
that runs the job, and GitHub reports the job as failed.
"""

from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path


def refusal(event_name: str, event: dict, author: str) -> str | None:
    """Why this runner does not take the job, or None when it does."""
    if event["repository"]["private"] is not True:
        return "the repository is public, and this runner is a person's PC"
    if not author:
        return None
    if event_name != "pull_request":
        return f"this runner only takes pull requests, not `{event_name}`"
    pull = event["pull_request"]
    opened_by = pull["user"]["login"]
    if opened_by.lower() != author.lower():
        return f"this runner only takes pull requests by {author}, and {opened_by} opened this one"
    pushed_by = event["sender"]["login"]
    if pushed_by.lower() != author.lower():
        return f"this runner only takes pushes by {author}, and this one is by {pushed_by}"
    if (pull["head"]["repo"] or {}).get("full_name") != event["repository"]["full_name"]:
        return "this runner takes no pull requests from forks"
    return None


def end_job() -> None:
    """Kill the runner's worker, the process that would go on to the job's steps."""
    workers = []
    for comm in Path("/proc").glob("[0-9]*/comm"):
        try:
            if comm.read_text(encoding="utf-8").strip() == "Runner.Worker":
                workers.append(int(comm.parent.name))
        except OSError:
            continue  # the process ended meanwhile
    for pid in workers:
        os.kill(pid, signal.SIGKILL)
    if not workers:
        os.kill(-1, signal.SIGKILL)  # everything in the container that this user may stop


def main() -> int:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        reason = refusal(os.environ["GITHUB_EVENT_NAME"], event, os.environ.get("HORIZON_PR_AUTHOR", ""))
    except (KeyError, TypeError, ValueError, OSError) as error:
        reason = f"the job's event could not be read ({type(error).__name__})"
    if reason is None:
        return 0
    print(f"::error::{reason}", flush=True)
    end_job()
    return 1


if __name__ == "__main__":
    sys.exit(main())
