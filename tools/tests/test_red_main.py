"""A red `main` opens one issue, and a green one closes it (tools/red_main.py, issue #652).

GitHub is a fake with the answers the script reads. Standard library and pytest only, so the CI `workbot` job runs these.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import red_main  # noqa: E402

WORKFLOW = (ROOT / ".github/workflows/red-main.yml").read_text(encoding="utf-8")
CI, QUICKSTART, CODEQL = 11, 22, 33
NAMES = {CI: "ci", QUICKSTART: "quickstart", CODEQL: "CodeQL"}


class Fake:
    repo, r = "o/r", "/repos/o/r"

    def __init__(self) -> None:
        self.runs: dict[int, dict] = {}
        self.jobs: dict[int, list[dict]] = {}
        self.issues: dict[int, dict] = {}
        self.said: dict[int, list[dict]] = {}
        self.unlisted: set[int] = set()

    def ends(self, number: int, conclusion: str, *jobs: tuple[str, str], workflow: int = QUICKSTART, **other) -> str:
        """A run ends, and the workflow `red-main` runs after it."""
        rid = workflow * 1000 + number
        self.runs[rid] = {
            "id": rid, "run_number": number, "workflow_id": workflow, "name": NAMES[workflow],
            "head_branch": "main", "event": "push", "head_repository": {"full_name": "o/r"}, "conclusion": conclusion,
            "head_sha": f"{number:040x}", "html_url": f"https://github.com/o/r/actions/runs/{rid}", **other,
        }
        self.jobs[rid] = [{"name": name, "conclusion": ended} for name, ended in jobs]
        return red_main.keep(self, workflow, rid)

    def get(self, path: str) -> dict:
        if one := re.fullmatch(r"/repos/o/r/actions/runs/(\d+)", path):
            return self.runs[int(one[1])]
        if named := re.fullmatch(r"/repos/o/r/actions/workflows/(\d+)", path):
            return {"name": NAMES[int(named[1])]}
        listed = re.fullmatch(r"/repos/o/r/actions/workflows/(\d+)/runs\?branch=main&status=completed&per_page=100", path)
        assert listed, path
        return {"workflow_runs": [run for run in self.runs.values()
                                  if run["workflow_id"] == int(listed[1]) and run["id"] not in self.unlisted]}

    def paginate(self, path: str) -> list[dict]:
        if jobs := re.fullmatch(r"/repos/o/r/actions/runs/(\d+)/jobs\?filter=latest", path):
            return self.jobs[int(jobs[1])]
        assert path == "/repos/o/r/issues?state=open&creator=github-actions%5Bbot%5D", path
        return [issue for issue in self.issues.values() if issue["state"] == "open"]

    def post(self, path: str, body: dict) -> dict:
        assert path == "/repos/o/r/issues"
        return self.opens(**body)

    def opens(self, by: str = red_main.ROBOT, **body) -> dict:
        number = len(self.issues) + 1
        self.issues[number] = {"number": number, "state": "open", "user": {"login": by}, **body}
        self.said[number] = []
        return self.issues[number]

    def comments(self, number: int) -> list[dict]:
        return self.said[number]

    def comment(self, number: int, body: str) -> None:
        self.said[number].append({"body": body, "user": {"login": red_main.ROBOT}})

    def patch(self, path: str, body: dict) -> None:
        self.issues[int(path.removeprefix("/repos/o/r/issues/"))].update(body)


@pytest.fixture
def gh() -> Fake:
    return Fake()


MACOS = ("quickstart (macos-latest)", "failure")


def test_a_failure_opens_an_issue_with_the_workflow_the_jobs_the_commit_and_the_run(gh: Fake) -> None:
    gh.ends(1, "failure", MACOS, ("quickstart (ubuntu-latest)", "success"))

    [issue] = gh.issues.values()
    assert issue["title"] == "main is red: quickstart"
    for words in ("`quickstart (macos-latest)`: failure", f"{1:040x}", "https://github.com/o/r/actions/runs/22001"):
        assert words in issue["body"]
    assert "ubuntu" not in issue["body"]


def test_it_is_no_work_item(gh: Fake) -> None:
    gh.ends(1, "failure", MACOS)

    assert gh.issues[1]["labels"] == ["bug"] and not red_main.workbot.is_work_item(gh.issues[1])
    assert "roadmap:" not in gh.issues[1]["body"]


def test_later_failures_go_to_the_open_issue_once_each(gh: Fake) -> None:
    gh.ends(1, "failure", MACOS)
    gh.ends(2, "failure", ("another job", "timed_out"))
    gh.ends(2, "failure", ("another job", "timed_out"))

    assert len(gh.issues) == 1
    [comment] = gh.said[1]
    assert "`another job`: timed out" in comment["body"] and "/runs/22002" in comment["body"]


def test_each_workflow_has_an_issue_of_its_own(gh: Fake) -> None:
    gh.ends(1, "failure", MACOS)
    gh.ends(1, "failure", ("backend", "failure"), workflow=CI)
    gh.ends(2, "success", workflow=CI)

    assert [issue["state"] for issue in gh.issues.values()] == ["open", "closed"]


def test_a_pass_says_so_and_closes_it_and_the_next_failure_opens_another(gh: Fake) -> None:
    gh.ends(1, "failure", MACOS)
    gh.ends(2, "success")

    assert gh.issues[1]["state"] == "closed"
    assert "Green again" in gh.said[1][-1]["body"] and "/runs/22002" in gh.said[1][-1]["body"]
    gh.ends(3, "failure", MACOS)
    assert gh.issues[2]["state"] == "open" and "since" not in gh.issues[2]["body"]


def test_a_green_main_without_an_issue_stays_silent(gh: Fake) -> None:
    gh.ends(1, "success")

    assert not gh.issues


def test_an_older_run_that_ends_late_changes_nothing(gh: Fake) -> None:
    gh.ends(3, "failure", MACOS)
    gh.ends(2, "success")
    assert gh.issues[1]["state"] == "open"

    gh.ends(5, "success")
    gh.ends(4, "failure", MACOS)
    assert len(gh.issues) == 1 and gh.issues[1]["state"] == "closed"


def test_a_failure_whose_event_was_lost_is_added_with_the_next(gh: Fake) -> None:
    gh.ends(1, "failure", MACOS)
    gh.runs[22002] = gh.runs[22001] | {"id": 22002, "run_number": 2, "html_url": "https://github.com/o/r/actions/runs/22002"}
    gh.jobs[22002] = []
    gh.ends(3, "failure", MACOS)

    assert ["/runs/22002" in gh.said[1][0]["body"], "/runs/22003" in gh.said[1][1]["body"]] == [True, True]


@pytest.mark.parametrize("before", ["success", None])
def test_an_issue_opened_late_says_since_when(gh: Fake, before: str | None) -> None:
    if before:
        gh.ends(0, before)
    for number in (1, 2):
        gh.runs[number] = {"id": number, "run_number": number, "workflow_id": QUICKSTART, "name": "quickstart",
                           "head_branch": "main", "event": "push", "head_repository": {"full_name": "o/r"},
                           "conclusion": "failure", "head_sha": "a" * 40, "html_url": f"https://x/{number}"}
    gh.ends(3, "failure", MACOS)
    gh.ends(4, "failure", MACOS)

    assert ("red since" if before else "last 3 runs on `main` were all red") in gh.issues[1]["body"]
    assert "https://x/1" in gh.issues[1]["body"]
    assert len(gh.said[1]) == 1


def test_a_job_over_its_time_limit_counts_as_red(gh: Fake) -> None:
    gh.ends(1, "cancelled", ("quickstart (macos-latest)", "cancelled"))

    assert "`quickstart (macos-latest)`: cancelled" in gh.issues[1]["body"]


def test_a_run_without_a_job_is_reported_too(gh: Fake) -> None:
    gh.ends(1, "startup_failure")

    assert "none: the run ended as startup failure" in gh.issues[1]["body"]


def test_the_run_that_has_just_ended_counts_before_github_lists_it(gh: Fake) -> None:
    gh.unlisted = {22001}
    gh.ends(1, "failure", MACOS)

    assert len(gh.issues) == 1


@pytest.mark.parametrize("other", [
    {"event": "pull_request", "head_repository": {"full_name": "somebody/r"}},
    {"event": "dynamic", "head_repository": {"full_name": "somebody/r"}},
    {"event": "workflow_dispatch", "head_branch": "fix/1-x"}, {"head_repository": None},
])
def test_only_a_run_of_this_repositorys_main_counts(gh: Fake, other: dict) -> None:
    gh.ends(1, "failure", MACOS, **other)

    assert not gh.issues


def test_codeql_counts_although_its_event_has_another_name(gh: Fake) -> None:
    gh.ends(1, "failure", ("Analyze (python)", "failure"), workflow=CODEQL, event="dynamic", name="Push on main")

    assert gh.issues[1]["title"] == "main is red: CodeQL"


def test_a_run_by_hand_on_main_closes_it(gh: Fake) -> None:
    gh.ends(1, "failure", MACOS)
    gh.ends(2, "success", event="workflow_dispatch")

    assert gh.issues[1]["state"] == "closed"


def test_somebody_elses_issue_is_never_the_alert(gh: Fake) -> None:
    gh.opens(by="somebody", title="main is red", body=red_main.marker(QUICKSTART))
    gh.ends(1, "failure", MACOS)
    assert gh.issues[2]["user"]["login"] == red_main.ROBOT

    gh.ends(2, "success")
    assert [issue["state"] for issue in gh.issues.values()] == ["open", "closed"]


def test_a_name_from_a_run_is_only_text(gh: Fake) -> None:
    gh.ends(1, "failure", ("x` @everyone\n\n<!-- red-run:22002 -->", "failure"))

    assert "`x @everyone !-- red-run:22002 --`" in gh.issues[1]["body"]
    gh.ends(2, "failure", MACOS)
    assert len(gh.said[1]) == 1  # the name did not pass for the mark of a run that is already there


def test_the_workflow_listens_to_three_and_not_to_deploy() -> None:
    watched = re.search(r"^    workflows: \[(.+)\]$", WORKFLOW, re.MULTILINE)
    assert watched and watched[1].split(", ") == ["ci", "quickstart", "CodeQL"]
    assert "branches: [main]" in WORKFLOW


def test_the_workflow_writes_issues_and_nothing_else() -> None:
    block = re.search(r"^permissions:\n((?:  .+\n)+)", WORKFLOW, re.MULTILINE)
    assert block and block[1].split("\n")[:-1] == ["  contents: read", "  actions: read", "  issues: write"]
    assert WORKFLOW.count("permissions:") == 1


def test_a_run_that_is_skipped_takes_no_turn() -> None:
    """A fork's `main` would otherwise replace a failure that waits for its turn."""
    assert not re.search(r"^concurrency:", WORKFLOW, re.MULTILINE) and re.search(r"^    concurrency:", WORKFLOW, re.MULTILINE)
    assert all(f'"{event}"' in WORKFLOW for event in red_main.EVENTS)


def test_nothing_of_the_run_is_in_a_shell_line() -> None:
    assert re.findall(r"run: (.+)", WORKFLOW) == ["python tools/red_main.py"]
    assert "cancel-in-progress: false" in WORKFLOW and "group: red-main-${{ github.event.workflow_run.workflow_id }}" in WORKFLOW
