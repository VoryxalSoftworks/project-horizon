"""Merge when ready: keep pull requests moving, and squash-merge each once every check on its head commit passed.

ADR-0019 (issue #238). A pull request is merged when all of these hold, and left alone otherwise:
    open, based on `main`, not a draft, no `merge:hold` label
    up to date with `main` (the ruleset's strict status checks): a PR that is behind waits
    every check run on the head commit completed as success, neutral or skipped; a re-run replaces
      the earlier run of the same name in the same check suite, but a passing run elsewhere never hides
      a failing one
    the newest `ci` run of the head commit succeeded: a job with `needs` gets its check run only once
      those jobs are done, so "every check run so far" is not every check, and a cancelled run marks the rest as skipped
    the newest status of each context on the head commit is success
    every context the `main` ruleset requires (.github/governance/rulesets/main.json) is among them:
      `horizon/*` as a commit status (workbot posts those), every other one as a check run
No review approval is needed: Tier 2-3 changes can't pass `horizon/approval` without `plan:approved`.
This workflow's own check run is ignored. The merge passes `sha`, so a push after the check makes
GitHub refuse it instead of landing unchecked code.

After the merges it does what a person would otherwise do by hand (issue #367):
    update: the oldest pull request that waits only because it is behind `main` gets `main` merged into its
      branch, so its checks run again. One at a time: none while another is up to date and being checked, as
      the first merge would leave the second behind again. A fork's branch is never touched, and one that
      GitHub refuses to update (a conflict) gives its turn to the next
    restart: a first attempt of `ci`, `quickstart` or `workbot` that failed or timed out has its failed jobs
      run again. A second failure is left for a person
    notice: a pull request with a conflict or a second failure gets the label `needs:human` and one comment with
      a request ready for an AI agent (issue #374). Both are cleared when the problem is gone
Merging by hand stays possible at any time: the next run carries on from the new `main`.

Run by .github/workflows/merge-when-ready.yml with a GitHub App token, so the merge starts `ci`,
`deploy`, `roadmap-progress` and `workbot` like a human merge, and an update starts the checks. Restarts use
the workflow's own token (`RERUN_TOKEN`): the App has no write access to Actions.

    py tools/governance/merge_when_ready.py [--repo OWNER/NAME] [--pr N] [--dry-run]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
from collections.abc import Sequence
from typing import Any

from _common import DEFAULT_REPO, ROOT, client, workbot

GitHubError = workbot.GitHubError

RULESET = ROOT / ".github" / "governance" / "rulesets" / "main.json"
OWN_WORKFLOW = ".github/workflows/merge-when-ready.yml"
OWN_JOB = "merge"
CI_WORKFLOW = "ci.yml"
CHECKS = (CI_WORKFLOW, "quickstart.yml")  # the workflows that test a head commit; a newer run replaces an older one
HUMAN_LABEL = "needs:human"
NOTICE = "<!-- merge-when-ready:notice -->"  # finds the robot's own comment again
SOLVED = f"{NOTICE}\nSolved: this pull request no longer waits for a person."
WORKBOT = "workbot.yml"  # one run per event of the pull request, and each must be green
CHECKING_FOR = dt.timedelta(hours=1)  # a run that takes longer, for example without a runner, holds nobody up
HOLD_LABEL = "merge:hold"
STATUS_PREFIX = "horizon/"  # required contexts workbot posts as commit statuses, never as check runs
PASSED = ("success", "neutral", "skipped")
BROKEN = ("failure", "timed_out", "cancelled")  # a job over its time limit ends the run as cancelled
BEHIND = "behind main by "


def required_contexts(path: pathlib.Path = RULESET) -> list[str]:
    """The status check contexts the `main` ruleset requires."""
    ruleset = json.loads(path.read_text(encoding="utf-8"))
    return [check["context"] for rule in ruleset["rules"] if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]]


def decide(pr: dict, check_runs: list[dict], statuses: list[dict], required: Sequence[str], behind_by: int) -> list[str]:
    """Why the PR can't be merged yet; an empty list means merge it."""
    reasons = []
    if pr["state"] != "open":
        reasons.append("not open")
    if pr["base"]["ref"] != "main":
        reasons.append("not to main")
    if pr.get("draft"):
        reasons.append("draft")
    if HOLD_LABEL in {label["name"] for label in pr.get("labels", [])}:
        reasons.append(f"labelled {HOLD_LABEL}")
    if behind_by:
        reasons.append(f"{BEHIND}{behind_by} commit(s): update the branch")

    # A re-run is a newer run of the same name in the same check suite. A run of the same name in another
    # suite (another workflow, perhaps one the PR added) is judged on its own, so it can't hide a failure.
    newest: dict[tuple[Any, str], dict] = {}
    for check in check_runs:
        key = ((check.get("check_suite") or {}).get("id"), check["name"])
        if key not in newest or check["id"] > newest[key]["id"]:
            newest[key] = check
    for check in sorted(newest.values(), key=lambda c: c["name"]):
        if check["status"] != "completed":
            reasons.append(f"{check['name']} is {check['status']}")
        elif check["conclusion"] not in PASSED:
            reasons.append(f"{check['name']} {check['conclusion']}")
    for s in statuses:  # the combined status already holds the newest one per context
        if s["state"] != "success":
            reasons.append(f"{s['context']} {s['state']}")
    run_names = {name for _, name in newest}
    status_names = {s["context"] for s in statuses}
    reasons += [f"{name} has not run" for name in required
                if name not in (status_names if name.startswith(STATUS_PREFIX) else run_names)]
    return reasons


def is_own_check_run(gh: Any, check: dict, workflow_of: dict[str, str]) -> bool:
    """Whether a check run is this workflow's own job; ``workflow_of`` caches run id -> workflow path."""
    if check.get("name") != OWN_JOB or (check.get("app") or {}).get("slug") != "github-actions":
        return False
    m = re.search(r"/actions/runs/(\d+)", check.get("details_url") or "")
    if not m:
        return False
    if m.group(1) not in workflow_of:
        try:
            workflow_of[m.group(1)] = gh.get(f"{gh.r}/actions/runs/{m.group(1)}").get("path", "")
        except GitHubError:
            return False
    return workflow_of[m.group(1)] == OWN_WORKFLOW


def evaluate(gh: Any, pr: dict, required: Sequence[str]) -> list[str]:
    sha = pr["head"]["sha"]
    workflow_of: dict[str, str] = {}
    runs = [c for c in gh.paginate(f"{gh.r}/commits/{sha}/check-runs") if not is_own_check_run(gh, c, workflow_of)]
    statuses = gh.get(f"{gh.r}/commits/{sha}/status").get("statuses", [])
    behind_by = gh.get(f"{gh.r}/compare/main...{sha}")["behind_by"]
    reasons = decide(pr, runs, statuses, required, behind_by)
    return reasons if ci_passed(gh, sha) else [*reasons, "ci has not passed"]


def runs_of(gh: Any, sha: str, workflow: str, event: str = "pull_request") -> list[dict]:
    """The runs of a workflow for the pull request's head commit."""
    return gh.get(f"{gh.r}/actions/workflows/{workflow}/runs?head_sha={sha}&event={event}")["workflow_runs"]


def newest_run(gh: Any, sha: str, workflow: str = CI_WORKFLOW) -> dict | None:
    return max(runs_of(gh, sha, workflow), key=lambda r: r["id"], default=None)


def ci_passed(gh: Any, sha: str) -> bool:
    """Whether the newest `ci` run of the pull request's head commit succeeded. No run yet means no."""
    newest = newest_run(gh, sha)
    return newest is not None and newest["conclusion"] == "success"


def being_checked(gh: Any, pr: dict, reasons: list[str], now: dt.datetime) -> bool:
    """Whether the pull request may still merge as it is: up to date, and its checks have not ended."""
    if pr.get("draft") or HOLD_LABEL in {label["name"] for label in pr.get("labels", [])}:
        return False
    if any(reason.startswith(BEHIND) for reason in reasons):
        return False
    sha = pr["head"]["sha"]
    runs = [run for workflow in CHECKS if (run := newest_run(gh, sha, workflow))]
    if not any(run["path"].endswith(f"/{CI_WORKFLOW}") for run in runs):  # a new commit's run is on its way
        started = [gh.get(f"{gh.r}/commits/{sha}")["commit"]["committer"]["date"]]
    else:
        started = [run["run_started_at"] for run in runs if run["conclusion"] is None]
    return any(now - workbot.parse_time(at) < CHECKING_FOR for at in started)


def update_next(gh: Any, waiting: list[tuple[dict, list[str]]], number: int | None, now: dt.datetime,
                dry_run: bool) -> list[str]:
    """Merge `main` into the branch of the oldest pull request that needs nothing else; what was done, for the log."""
    checking = [pr["number"] for pr, reasons in waiting if being_checked(gh, pr, reasons, now)]
    if checking:
        return [f"#{checking[0]} is being checked: no branch is updated meanwhile"]
    lines = []
    for pr, reasons in sorted(waiting, key=lambda item: item[0]["number"]):
        n, repo = pr["number"], (pr["head"].get("repo") or {}).get("full_name")
        if number not in (None, n) or repo != pr["base"]["repo"]["full_name"]:
            continue
        if len(reasons) != 1 or not reasons[0].startswith(BEHIND):
            continue
        if dry_run:
            return [*lines, f"#{n}: would be updated with main"]
        try:
            gh.request("PUT", f"{gh.r}/pulls/{n}/update-branch", {"expected_head_sha": pr["head"]["sha"]})
        except GitHubError as exc:  # a conflict, or the branch moved: a person or the next run
            lines.append(f"#{n}: not updated ({exc})")
            continue
        return [*lines, f"#{n}: updated with main, its checks run again"]
    return lines


def restart_failed(gh: Any, rerun: Any, prs: list[dict], dry_run: bool) -> list[str]:
    """Run the failed jobs of every first attempt once more; what was done, for the log."""
    lines = []
    for pr in prs:
        sha = pr["head"]["sha"]
        runs = [run for workflow in CHECKS if (run := newest_run(gh, sha, workflow))]
        for broken in [*runs, *runs_of(gh, sha, WORKBOT, "pull_request_target")]:
            if broken["conclusion"] not in BROKEN or broken["run_attempt"] != 1:
                continue
            what = f"#{pr['number']}: {broken['path'].rpartition('/')[2].removesuffix('.yml')} {broken['conclusion']}"
            if dry_run:
                lines.append(f"{what}, its failed jobs would run again")
                continue
            try:
                # A push during this run of the robot: restarting the old commit's checks would cancel the new ones.
                if gh.get(f"{gh.r}/pulls/{pr['number']}")["head"]["sha"] != sha:
                    lines.append(f"{what}, not restarted: the branch has a newer commit")
                    continue
                rerun.request("POST", f"{gh.r}/actions/runs/{broken['id']}/rerun-failed-jobs")
                lines.append(f"{what}, its failed jobs run again")
            except GitHubError as exc:
                lines.append(f"{what}, not restarted ({exc})")
    return lines


def why_stuck(gh: Any, pr: dict, reasons: list[str]) -> tuple[str, str] | None:
    """What a person has to settle, and what to ask an agent for. None: nothing. Both come from fixed sentences:
    nothing written in the pull request may end up in a request that an agent will follow."""
    if any(reason.startswith(BEHIND) for reason in reasons):
        if gh.get(f"{gh.r}/pulls/{pr['number']}").get("mergeable") is False:  # None: GitHub is still working it out
            return ("It conflicts with `main`.",
                    "It conflicts with main. Merge main into its branch and resolve the conflict, keeping what both "
                    "sides meant.")
    sha = pr["head"]["sha"]
    runs = [run for workflow in CHECKS if (run := newest_run(gh, sha, workflow))]
    for broken in [*runs, *runs_of(gh, sha, WORKBOT, "pull_request_target")]:
        if broken["conclusion"] in BROKEN and broken["run_attempt"] > 1:
            url = f"https://github.com{gh.r.removeprefix('/repos')}/actions/runs/{broken['id']}"
            return (f"Its checks failed again after a restart: {url}",
                    f"Its checks failed twice: {url}. Read the log of the failed jobs, find the cause and fix it. "
                    "Do not skip or weaken a test to make it pass.")
    return None


def notice(gh: Any, pr: dict, what: str, request: str) -> str:
    return f"""{NOTICE}
**This pull request needs a person.** {what}

The decision is yours, the work can be your AI agent's. Paste this into it:

```text
Pull request #{pr["number"]} of {gh.r.removeprefix("/repos/")} cannot merge by itself. {request}
Work in a separate worktree on the pull request's own branch, and run the checks that AGENTS.md names.
Then tell me in a few plain lines what was wrong, what you changed and the main risk, and push to that branch once
I say yes. If there is more than one reasonable way out, ask me first.
```

The label `{HUMAN_LABEL}` goes away by itself once this is settled."""


def tell_people(gh: Any, waiting: list[tuple[dict, list[str]]], number: int | None, dry_run: bool) -> list[str]:
    """Keep the label and the one comment of each stuck pull request up to date; what was done, for the log."""
    lines = []
    for pr, reasons in waiting:
        n, labels = pr["number"], {label["name"] for label in pr.get("labels", [])}
        if number not in (None, n) or pr.get("draft") or HOLD_LABEL in labels:
            continue
        issue = f"{gh.r}/issues/{n}"
        try:
            stuck = why_stuck(gh, pr, reasons)
            if stuck is None and HUMAN_LABEL not in labels:
                continue
            own = next((c for c in gh.paginate(f"{issue}/comments")
                        if c["body"].startswith(NOTICE) and c["user"]["type"] == "Bot"), None)
            body = notice(gh, pr, *stuck) if stuck else SOLVED
            # Already said, or a `needs:human` that is not the robot's. A label a person took off stays off.
            if own["body"].strip() == body if own else stuck is None:
                continue
            lines.append(f"#{n}: {'needs a person: ' + stuck[0] if stuck else 'no longer needs a person'}")
            if dry_run:
                continue
            if stuck:
                gh.request("POST", f"{issue}/labels", {"labels": [HUMAN_LABEL]})
            else:
                gh.request("DELETE", f"{issue}/labels/{HUMAN_LABEL.replace(':', '%3A')}")
            if own:
                gh.request("PATCH", f"{gh.r}/issues/comments/{own['id']}", {"body": body})
            else:
                gh.request("POST", f"{issue}/comments", {"body": body})
        except GitHubError as exc:
            lines.append(f"#{n}: notice not written ({exc})")
    return lines


def run(gh: Any, required: Sequence[str], number: int | None = None, dry_run: bool = False,
        rerun: Any = None, now: dt.datetime | None = None) -> int:
    """Merge what is ready, then update one branch and restart failed checks. ``rerun`` is the client that may
    restart runs; without it nothing is restarted. ``number`` limits all of it to one pull request."""
    now = now or dt.datetime.now(dt.UTC)
    everyone = list(gh.paginate(f"{gh.r}/pulls?state=open&base=main"))
    prs = [gh.get(f"{gh.r}/pulls/{number}")] if number else everyone
    lines, merged = [], set()
    for pr in prs:
        n, sha = pr["number"], pr["head"]["sha"]
        reasons = evaluate(gh, pr, required)
        if reasons:
            line = f"#{n}: waiting: {'; '.join(reasons)}"
        elif dry_run:
            line = f"#{n}: ready (dry run, not merged)"
        else:
            try:
                gh.request("PUT", f"{gh.r}/pulls/{n}/merge",
                           {"merge_method": "squash", "sha": sha, "commit_title": f"{pr['title']} (#{n})"})
                line = f"#{n}: merged {sha[:7]}"
                merged.add(n)
            except GitHubError as exc:  # e.g. 409 head moved, 405 not mergeable: the next run tries again
                line = f"#{n}: merge refused ({exc})"
                if os.environ.get("GITHUB_ACTIONS"):
                    print(f"::warning title=Merge refused::{line}")
        print(line)
        lines.append(line)
    # Judged again: a merge above has left the others behind.
    waiting = [(pr, evaluate(gh, pr, required)) for pr in everyone if pr["number"] not in merged]
    done = update_next(gh, waiting, number, now, dry_run)
    if rerun is not None:
        done += restart_failed(gh, rerun, [pr for pr, _ in waiting if number in (None, pr["number"])], dry_run)
    done += tell_people(gh, waiting, number, dry_run)
    for line in done:
        print(line)
    lines += done
    if not prs:
        print("No open pull requests to main.")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### merge-when-ready\n\n" + "".join(f"- {line}\n" for line in lines or ["no open PRs to main"]))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", help=f"OWNER/NAME (default: $GITHUB_REPOSITORY or {DEFAULT_REPO})")
    parser.add_argument("--pr", type=int, help="evaluate this pull request only")
    parser.add_argument("--dry-run", action="store_true", help="report what would merge, merge nothing")
    args = parser.parse_args(argv)
    # GH_TOKEN is the App token in the workflow. Prefer it, so a GITHUB_TOKEN in the environment (whose
    # merges start no workflow) is never used by mistake.
    token = os.environ.get("GH_TOKEN")
    gh = workbot.GitHub(token, args.repo or os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO)) if token else client(args.repo)
    rerun = workbot.GitHub(os.environ["RERUN_TOKEN"], gh.repo) if os.environ.get("RERUN_TOKEN") else None
    return run(gh, required_contexts(), number=args.pr, dry_run=args.dry_run, rerun=rerun or (gh if args.dry_run else None))


if __name__ == "__main__":
    sys.exit(main())
