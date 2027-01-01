"""Runner selection in the GitHub Actions workflows (issues #199, #331, #333 and #345).

While the repository is public, every job runs on GitHub-hosted runners. While it is private, a pull request's checks run
on its author's own PC unless `HORIZON_PR_RUNNERS` is `shared`, and every other job on a self-hosted runner named by the
`HORIZON_RUNNER` repository variable; unset, on GitHub-hosted runners. Standard library and pytest only, so the CI
`workbot` job runs these without installing the backend.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import ci_scope  # noqa: E402

WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

# Read from the event GitHub sent, at the start of each run. Public, or missing: GitHub's own runners.
PRIVATE = "github.event.repository.private"
RUNNER = f"${{{{ {PRIVATE} && vars.HORIZON_RUNNER || 'ubuntu-latest' }}}}"
# A pull request from a branch of this repository, opened by a person, who also made this push: never a fork, a bot,
# someone else's commits, a push to main or a schedule.
AUTHOR = "github.event.pull_request.user.login"
OWN = (
    "vars.HORIZON_PR_RUNNERS != 'shared' && github.event_name == 'pull_request' && "
    "github.event.pull_request.head.repo.full_name == github.repository && "
    "github.event.pull_request.user.type != 'Bot' && "
    f"github.event.sender.login == {AUTHOR}"
)
PR_RUNNER = (
    f"${{{{ {PRIVATE} && ({OWN} && format('horizon-ci-{{0}}', {AUTHOR}) || vars.HORIZON_RUNNER) || 'ubuntu-latest' }}}}"
)
CONTRIBUTOR_WORKFLOWS = {"ci.yml", "quickstart.yml"}
# Short jobs that start no containers (issue #207): a second runner takes them, so they never wait behind CI.
LIGHT_RUNNER = f"${{{{ {PRIVATE} && (vars.HORIZON_RUNNER_LIGHT || vars.HORIZON_RUNNER) || 'ubuntu-latest' }}}}"
LIGHT_WORKFLOWS = {"workbot.yml", "workbot-sweep.yml", "roadmap-progress.yml", "ai-review.yml", "merge-when-ready.yml",
                   "red-main.yml"}
MATRIX_RUNNER = "${{ matrix.os }}"  # quickstart: its matrix picks the runner (see below)
# The MSI of the Bridge Agent is built and installed on Windows (issue #327). The label is GitHub's own runner whatever the
# visibility, so these jobs reach nobody's PC.
WINDOWS_RUNNER = "windows-latest"
WINDOWS_JOBS = ["agent-release.yml", "ci.yml"]  # one job in each


def runs_on_lines() -> list[tuple[str, int, str]]:
    """Every `runs-on:` value as (workflow, line number, value)."""
    found = []
    for path in WORKFLOWS:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = re.match(r"\s*runs-on:\s*(.+?)\s*$", line)
            if match:
                found.append((path.name, number, match.group(1)))
    return found


def test_workflows_found() -> None:
    assert WORKFLOWS, ".github/workflows has no workflow files"
    assert runs_on_lines(), "no runs-on lines found"


def test_no_job_reaches_a_pc_while_the_repository_is_public() -> None:
    """Every runner choice starts with the visibility and falls back to GitHub's runners (issue #345)."""
    for path in WORKFLOWS:
        for line in path.read_text(encoding="utf-8").splitlines():
            choice = re.match(r"\s*(?:-\s+)?runs-on:(.*)", line)
            if choice and choice.group(1).strip() not in (MATRIX_RUNNER, WINDOWS_RUNNER):
                assert choice.group(1).startswith(f" ${{{{ {PRIVATE} && "), f"{path.name}: {line.strip()}"
                assert choice.group(1).endswith(" || 'ubuntu-latest' }}"), f"{path.name}: {line.strip()}"
            elif not line.lstrip().startswith("#") and re.search(r"horizon-(ci|wsl)|vars\.HORIZON_\w*RUNNER", line):
                assert re.match(rf"\s*os: \$\{{\{{ {re.escape(PRIVATE)} && \(", line), f"{path.name}: {line.strip()}"


def test_only_the_agents_msi_runs_on_windows() -> None:
    assert sorted(name for name, _, value in runs_on_lines() if value == WINDOWS_RUNNER) == WINDOWS_JOBS


def test_linux_jobs_use_runner_variable() -> None:
    wrong = [
        f"{name}:{number}: runs-on: {value}"
        for name, number, value in runs_on_lines()
        if name not in LIGHT_WORKFLOWS | CONTRIBUTOR_WORKFLOWS and value not in (RUNNER, WINDOWS_RUNNER)
    ]
    assert not wrong, f"runs-on must be {RUNNER}:\n" + "\n".join(wrong)


def test_pr_jobs_ask_for_the_authors_runner() -> None:
    values = [value for name, _, value in runs_on_lines() if name == "ci.yml"]
    assert values and set(values) == {PR_RUNNER, WINDOWS_RUNNER}


def test_only_ci_and_quickstart_use_contributor_labels() -> None:
    """Workbot, merge, deploy and infra hold secrets or write access: they stay on the shared pools."""
    users = {
        path.name
        for path in WORKFLOWS
        if re.search(r"horizon-ci-|HORIZON_PR_RUNNERS", path.read_text(encoding="utf-8"))
    }
    assert users == CONTRIBUTOR_WORKFLOWS


def test_short_jobs_use_the_light_runner() -> None:
    wrong = [
        f"{name}:{number}: runs-on: {value}"
        for name, number, value in runs_on_lines()
        if name in LIGHT_WORKFLOWS and value != LIGHT_RUNNER
    ]
    assert not wrong, f"runs-on must be {LIGHT_RUNNER}:\n" + "\n".join(wrong)


def test_the_light_runner_never_starts_containers() -> None:
    """Service containers bind fixed host ports; two runners at once would clash on them."""
    for name in LIGHT_WORKFLOWS:
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s+(services|container):|docker |kind-action", text, re.MULTILINE), name


def test_only_quickstart_uses_a_matrix_runner() -> None:
    matrix_jobs = {name for name, _, value in runs_on_lines() if value == MATRIX_RUNNER}
    assert matrix_jobs <= {"quickstart.yml"}, f"unexpected matrix runners: {sorted(matrix_jobs)}"


def test_quickstart_matrix_skips_hosted_only_os() -> None:
    """On the author's PC or with HORIZON_RUNNER set, the matrix is that runner alone: no Windows or macOS legs."""
    text = (ROOT / ".github" / "workflows" / "quickstart.yml").read_text(encoding="utf-8")
    match = re.search(r"^\s*os:\s*\$\{\{(.+)\}\}\s*$", text, re.MULTILINE)
    assert match, "quickstart.yml has no matrix os expression"
    expression = match.group(1).strip()
    pcs = (
        f"{PRIVATE} && ({OWN} && fromJSON(format('[\"horizon-ci-{{0}}\"]', {AUTHOR})) || "
        "vars.HORIZON_RUNNER && fromJSON(format('[\"{0}\"]', vars.HORIZON_RUNNER))) || "
    )
    assert expression.startswith(pcs)
    fallback = expression.removeprefix(pcs)
    assert "horizon" not in fallback.lower()
    assert "ubuntu-latest" in fallback and "windows-latest" in fallback


def test_macos_runs_after_the_merge_or_by_hand_and_never_on_a_pull_request() -> None:
    """Its runners are scarce, so no pull request waits for one; a branch that needs a Mac asks for it (issue #652)."""
    text = (ROOT / ".github" / "workflows" / "quickstart.yml").read_text(encoding="utf-8")
    [matrix] = re.findall(r"^\s*os: (.+)$", text, re.MULTILINE)
    by_hand, push, pull_request = matrix.split("vars.HORIZON_RUNNER))) || ")[1].split(" || ", 1)[0], *matrix.rsplit(" || ", 2)[1:]
    assert by_hand == "github.event_name == 'workflow_dispatch' && fromJSON('[\"macos-latest\"]')"
    assert "macos-latest" in push and "macos" not in pull_request
    assert re.search(r"^  workflow_dispatch:$", text, re.MULTILINE)


def runs_a_month(cron: str) -> int:
    minute, hour, day, month, weekday = cron.split()
    assert minute.isdigit() and (day, month, weekday) == ("*", "*", "*"), f"unknown schedule: {cron}"
    every = re.fullmatch(r"\*(?:/(\d+))?", hour)
    return 30 * (len(range(0, 24, int(every.group(1) or 1))) if every else len(hour.split(",")))


def test_scheduled_robots_cost_little() -> None:
    """GitHub bills each run of a private repository as a minute at least, also when there is nothing to do (#356)."""
    crons = [
        cron
        for name in ("merge-when-ready.yml", "workbot-sweep.yml")
        for cron in re.findall(r'- cron: "(.+)"', (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    ]
    assert len(crons) == 2 and sum(map(runs_a_month, crons)) <= 300


# --------------------------------------------------------------------------- which ci jobs run (issues #338, #356)

ALWAYS = {"changes", "docs", "secrets", "workbot"}


def ci_jobs() -> dict[str, str]:
    """Every job of ci.yml and its text."""
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([\w-]+):\n", text, flags=re.MULTILINE)[1:]
    return dict(zip(parts[::2], parts[1::2], strict=True))


def condition(job: str) -> str:
    """The job's own `if`, on one line."""
    match = re.search(r"^    if: (?:>-\n)?(.+(?:\n      .+)*)", job, re.MULTILINE)
    return " ".join(match.group(1).split()) if match else ""


def needs(job: str) -> set[str]:
    match = re.search(r"^    needs: (.+)$", job, re.MULTILINE)
    return set(re.findall(r"[\w-]+", match.group(1))) if match else set()


def test_light_checks_always_run() -> None:
    jobs = ci_jobs()
    assert set(jobs) == ALWAYS | set(ci_scope.SKIPS), "a new job goes in tools/ci_scope.py, or always runs"
    for name in ALWAYS:
        assert not condition(jobs[name]) and not needs(jobs[name]), name


@pytest.mark.parametrize("name", ci_scope.SKIPS)
def test_heavy_jobs_run_unless_told_not_to(name: str) -> None:
    """Only the output `false` skips a job: if `changes` fails, its outputs are empty and everything runs."""
    job = ci_jobs()[name]
    assert "changes" in needs(job)
    start = f"${{{{ !cancelled() && needs.changes.outputs.{name} != 'false'"
    assert condition(job).startswith(start)
    if name != "preview":
        assert condition(job) == start + " }}"


def test_only_the_changes_job_narrows_a_push_to_main() -> None:
    """Workbot takes a green run on main as proof of an issue's code (issue #349), so a job is left out of that run only
    when it is already proven for the same files: test_ci_scope.py holds `changes` to that, and no `if` asks for the event.
    """
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "\non:\n  pull_request:\n  push:\n    branches: [main]\n  merge_group:\n\n" in text, "no path filters"
    for name, job in ci_jobs().items():
        assert "github." not in condition(job), f"{name} depends on the event"
        assert "continue-on-error" not in job, f"{name} can fail in a green run"


def test_changes_passes_on_every_answer() -> None:
    job = ci_jobs()["changes"]
    outputs = dict(re.findall(r"^      ([\w-]+): \$\{\{ steps\.scope\.outputs\.([\w-]+) \}\}$", job, re.MULTILINE))
    assert outputs == {name: name for name in ci_scope.SKIPS}
    assert "fetch-depth: 2" in job, "the script compares the merge commit with its first parent"
    assert 'run: python3 tools/ci_scope.py "$GITHUB_EVENT_NAME"' in job


def test_preview_starts_with_the_other_jobs() -> None:
    """Waiting for `backend` made it the last job to end, minutes after the rest (issue #356). A merge still needs
    both: they are required checks."""
    assert needs(ci_jobs()["preview"]) == {"changes"}
    ruleset = (ROOT / ".github" / "governance" / "rulesets" / "main.json").read_text(encoding="utf-8")
    assert '"backend"' in ruleset and '"preview"' in ruleset


def test_preview_joins_the_services_after_the_cluster_exists() -> None:
    """The network `kind` comes with the cluster, which is created while the services start (preview-images.sh)."""
    job = ci_jobs()["preview"]
    steps = ["preview-images.sh store", "install_only: true", "preview-images.sh prepare", "preview-workflow.sh join",
             "helm upgrade --install"]
    assert sorted(steps, key=job.index) == steps


# What the job proves, in its order. A check that is taken out, or moved, changes this list in the same pull request (#609).
PREVIEW_STEPS = [
    "preview-images.sh store",
    "preview-images.sh prepare ${{ github.sha }}",
    "preview-workflow.sh join",
    "smoke.sh horizon horizon preview ${{ github.sha }}",
    "preview-workflow.sh check horizon horizon-api",
    "preview-workflow.sh browser horizon",
    "preview-workflow.sh schedule horizon horizon-api",
    "preview-workflow.sh queues horizon",
    "preview-workflow.sh stopped horizon horizon",
    "preview-workflow.sh scheduled horizon horizon-api",
    "preview-images.sh summary",
    "preview-workflow.sh logs horizon",
    "preview-workflow.sh down",
]
# What runs inside a part or beside a step: a phrase of the check itself, in the commands that have to hold it.
PREVIEW_INSIDE = {
    ("preview-images.sh", "check-gateway"): ["needs image-gateway", "--read-only", "/healthz", '"$code" = 401'],
    ("preview-images.sh", "check-worker"): ["needs image-worker", "import horizon.ml.foundation.chronos"],
    ("preview-images.sh", "check-console"): ["bash infra/scripts/console-images.sh"],
    ("preview-workflow.sh", "network"): ["reaches_the_database_only", "horizon-worker-webhooks"],
    ("preview-workflow.sh", "invitation"): ["queues.py invitation"],
    ("preview-workflow.sh", "check"): [
        "beside network", "queues.py webhook", "beside invitation", "migrations/workflow.py", "\n    joined\n",
    ],
    ("preview-workflow.sh", "browser"): [
        "beside console-network", "beside console ", "@horizon/web run e2e", "\n    joined\n",
    ],
    ("preview-workflow.sh", "console-network"): [
        "deploy/horizon-console ", "deploy/horizon-provisioner ", "another pod reached the console",
    ],
    ("preview-workflow.sh", "console"): ["/console/v1/plans", "@horizon/console run e2e", '"$0" created'],
}


def test_preview_keeps_every_check() -> None:
    job = ci_jobs()["preview"]
    assert re.findall(r"run: bash infra/scripts/(.+)", job) == PREVIEW_STEPS
    assert "helm upgrade --install horizon" in job
    parts = re.search(r"^parts=\((.+)\)$", _script("preview-images.sh"), re.MULTILINE)
    assert parts and parts[1].split() == [
        '"${images[@]/#/image-}"', "cluster", "services", "browser", "load", "check-gateway", "check-worker", "check-console",
    ]
    for (script, command), phrases in PREVIEW_INSIDE.items():
        body = re.search(rf"^ +{command}\)(.*?)^ +;;$", _script(script), re.MULTILINE | re.DOTALL)
        assert body, command
        for phrase in phrases:
            assert phrase in body[1], (command, phrase)


def _script(name: str) -> str:
    return (ROOT / "infra/scripts" / name).read_text(encoding="utf-8")


def test_only_githubs_own_runners_get_another_image_store() -> None:
    """It restarts Docker, which on a person's PC would stop what runs there."""
    step = re.search(r"- name: Docker's classic image store.*\n +if: (.+)\n +run: (.+)", ci_jobs()["preview"])
    assert step and step.groups() == (
        "runner.environment == 'github-hosted'", "bash infra/scripts/preview-images.sh store",
    )


def test_the_dependencies_point_to_what_they_cost() -> None:
    project = (ROOT / "backend/pyproject.toml").read_text(encoding="utf-8")
    guide = (ROOT / "docs/03-engineering/development-workflow.md").read_text(encoding="utf-8")
    for start in ("dependencies = [", "ml = [", "foundation = ["):
        before = project[: project.index(f"\n{start}")].splitlines()
        comment = [line for line in before[-4:] if line.startswith("#")]
        assert any("development-workflow.md" in line for line in comment), start
    assert "\n#### What makes an image large or slow\n" in guide


def test_ci_leaves_no_unit_test_out() -> None:
    """Tests marked `slow` are left out on a contributor's PC only (issue #411)."""
    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    [command] = re.findall(r"- run: (uv run pytest .*)", text)
    assert " -m" not in command and "slow" not in command
    assert "slow" not in re.search(r"^addopts = .*$", (ROOT / "backend/pyproject.toml").read_text(encoding="utf-8"), re.M)[0]
