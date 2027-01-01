"""Repository layout, task runner and quickstart checks (issue #1).

Each test pins one acceptance criterion so later changes can't drift silently. Standard library and
pytest only, so the CI `workbot` job runs them without installing the backend.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import check  # noqa: E402

MAKE_TARGETS = ["setup", "up", "down", "reset", "seed", "test", "lint", "fmt", "check"]
LAYOUT_ROOTS = ("backend", "apps", "infra", "tools")  # apps/ holds the frontend (apps/web)


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


# -- Layout -------------------------------------------------------------------------------------------


def documented_dirs() -> list[str]:
    """Directories in the repository-structure.md §1 tree under the four layout roots."""
    doc = read("docs/03-engineering/repository-structure.md")
    tree = re.search(r"## 1\. Layout\s+```\n(.*?)```", doc, re.S)
    assert tree, "repository-structure.md §1 tree not found"
    stack: list[str] = []
    found: list[str] = []
    for line in tree.group(1).splitlines():
        m = re.match(r"^((?:│   |    )*)(?:├── |└── )(\S+)", line)
        if not m:
            continue
        depth = len(m.group(1)) // 4
        name = m.group(2)
        stack = stack[:depth]
        if not name.endswith("/"):
            continue
        stack.append(name.rstrip("/"))
        path = "/".join(stack)
        if path.split("/")[0] not in LAYOUT_ROOTS:
            continue
        brace = re.search(r"\{(.+?)\}", path)
        found += [path.replace(brace.group(0), v) for v in brace.group(1).split(",")] if brace else [path]
    return found


def test_layout_matches_repository_structure() -> None:
    dirs = documented_dirs()
    assert "apps/web" in dirs and "backend/src/horizon/modules/audit" in dirs  # the parser sees the tree
    missing = [d for d in dirs if not (ROOT / d).is_dir()]
    assert not missing, f"documented but missing: {missing}"


def test_web_scaffold_backlog_path_matches_layout() -> None:
    # Issue #153: the backlog item for the web scaffold names the path the layout documents.
    backlog = read(".github/roadmap/backlog/phase-0.toml")
    item = next(it for it in tomllib.loads(backlog)["issue"] if it["key"] == "p0-web-scaffold")
    paths = re.findall(r"`([^`]+)`", " ".join(item["acceptance"]))
    assert "apps/web" in paths and "apps/web" in documented_dirs()
    files = (ROOT / ".github/roadmap/backlog").glob("*.toml")
    stale = [p.name for p in files if "frontend/web" in p.read_text(encoding="utf-8")]
    assert not stale, f"backlog files still say frontend/web: {stale}"


# -- Workspaces ---------------------------------------------------------------------------------------


def test_uv_workspace_root() -> None:
    # repository-structure §1: backend/pyproject.toml is the uv workspace root, driven from the repo root.
    assert (ROOT / "backend/pyproject.toml").is_file()
    assert not (ROOT / "pyproject.toml").exists(), "the uv workspace root is backend/, not the repo root"
    makefile = read("Makefile")
    assert "--project backend" in makefile or "--directory backend" in makefile


def test_pnpm_workspace_declared() -> None:
    pkg = json.loads(read("package.json"))
    assert pkg.get("private") is True
    assert str(pkg.get("packageManager", "")).startswith("pnpm@")
    ws = read("pnpm-workspace.yaml")
    for glob in ("apps/*", "packages/*"):
        assert re.search(rf"^\s*-\s*['\"]?{re.escape(glob)}['\"]?\s*$", ws, re.M), glob


# -- Task runner --------------------------------------------------------------------------------------


def test_make_help_lists_targets() -> None:
    out = subprocess.run(
        [sys.executable, str(ROOT / "tools/make_help.py"), str(ROOT / "Makefile")],
        check=True, capture_output=True, text=True,
    ).stdout
    if shutil.which("make") and shutil.which("uv"):
        out = subprocess.run(["make", "-s", "help"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    listed = re.findall(r"^\s*(\S+)\s{2,}\S", out, re.M)
    assert [t for t in MAKE_TARGETS if t not in listed] == [], out
    phony = re.search(r"^\.PHONY:(.*)$", read("Makefile"), re.M)
    assert phony and set(MAKE_TARGETS) <= set(phony.group(1).split())


def recipe(target: str) -> str:
    m = re.search(rf"^{target}:.*\n((?:\t.*\n)+)", read("Makefile"), re.M)
    assert m, f"no recipe for {target}"
    return m.group(1)


def test_make_check_wraps_check_py() -> None:
    assert "tools/check.py" in recipe("check")


def test_make_seed_runs_the_synthetic_generator() -> None:
    # #73: until ingestion exists, seed writes files to the git-ignored data/ directory.
    body = recipe("seed")
    assert "horizon.synthetic" in body and "data/synthetic" in body
    assert "data/" in read(".gitignore").splitlines()


@pytest.mark.skipif(not (shutil.which("make") and shutil.which("uv")), reason="GNU make not installed")
def test_make_targets_behave() -> None:
    # Runs in the quickstart workflow on Linux, macOS and Windows, where make is installed.
    dry = subprocess.run(["make", "-n", "check"], cwd=ROOT, capture_output=True, text=True)
    assert dry.returncode == 0 and "tools/check.py" in dry.stdout, dry.stderr
    seed = subprocess.run(["make", "-n", "seed", "PROFILE=tiny"], cwd=ROOT, capture_output=True, text=True)
    assert seed.returncode == 0 and "horizon.synthetic --profile tiny" in seed.stdout, seed.stderr


def test_check_py_web_area_runs_pnpm_recursive() -> None:
    web = check.CHECKS["web"]
    assert web and all(cmd[:3] == ["pnpm", "-r", "--if-present"] for _, cmd, _, _ in web)


def test_module_boundaries_checked_by_check_py_and_ci() -> None:
    # #71: the import-linter contracts in backend/pyproject.toml run locally and on every PR.
    assert any("lint-imports" in cmd for _, cmd, _, _ in check.CHECKS["backend"])
    assert "uv run lint-imports" in read(".github/workflows/ci.yml")
    assert "[tool.importlinter]" in read("backend/pyproject.toml")


def test_ci_runs_web_checks() -> None:
    # #75: every PR installs the pnpm workspace from its lock file, then lints (ESLint + Prettier),
    # type-checks, tests (Vitest) and builds the web app.
    match = re.search(r"^  web:\n(.*?)(?=^  \S|\Z)", read(".github/workflows/ci.yml"), re.M | re.S)
    assert match, "ci.yml has no `web` job"
    job = match.group(1)
    assert "pnpm/action-setup" in job and "actions/setup-node" in job
    steps = ["pnpm install --frozen-lockfile", "run lint", "run typecheck", "run test", "run build"]
    positions = [job.find(step) for step in steps]
    assert all(p >= 0 for p in positions), dict(zip(steps, positions, strict=True))
    assert positions == sorted(positions), "install, lint, typecheck, test and build run in that order"


def test_web_app_scripts_match_check_py() -> None:
    # The scripts `tools/check.py web` runs exist in the web app, so local checks equal CI.
    scripts = json.loads(read("apps/web/package.json"))["scripts"]
    for _, cmd, _, _ in check.CHECKS["web"]:
        assert cmd[-1] in scripts, f"apps/web/package.json has no `{cmd[-1]}` script"
    assert "eslint" in scripts["lint"] and "prettier --check" in scripts["lint"]
    assert scripts["test"].startswith("vitest run")


def test_check_py_area_list_documented() -> None:
    doc = check.__doc__ or ""
    for area in check.CHECKS:
        assert area in doc, f"area {area} not in the check.py docstring"
    agents = read("AGENTS.md")
    assert "[" + "\\|".join(check.CHECKS) + "]" in agents, "AGENTS.md command table lists other areas"


def test_check_py_skips_web_without_packages(tmp_path: Path) -> None:
    assert check.has_web_packages(tmp_path) is False
    (tmp_path / "apps/web").mkdir(parents=True)
    (tmp_path / "apps/web/package.json").write_text("{}", encoding="utf-8")
    assert check.has_web_packages(tmp_path) is True


# -- Pre-commit ---------------------------------------------------------------------------------------


def test_precommit_hooks() -> None:
    ids = set(re.findall(r"^\s*-\s*id:\s*(\S+)", read(".pre-commit-config.yaml"), re.M))
    assert {"ruff-check", "ruff-format", "gitleaks", "end-of-file-fixer"} <= ids, ids
    contributing = read("CONTRIBUTING.md")
    assert "pre-commit" in contributing and "optional" in contributing.lower()


# -- README -------------------------------------------------------------------------------------------


def quickstart() -> str:
    readme = read("README.md")
    first = re.search(r"^## (.+?)$(.*?)(?=^## |\Z)", readme, re.M | re.S)
    assert first, "README has no ## section"
    assert first.group(1).startswith("Quickstart"), f"README opens with '{first.group(1)}', not Quickstart"
    return first.group(2)


def setup_commands() -> list[str]:
    block = re.search(r"```(?:bash|sh|shell)\n(.*?)```", quickstart(), re.S)
    assert block, "no shell block in the Quickstart"
    return [ln.split("  #")[0].strip() for ln in block.group(1).splitlines() if ln.strip() and not ln.startswith("#")]


def test_readme_opens_with_quickstart() -> None:
    section = quickstart()
    for heading in ("### What runs today", "### Run it with synthetic data", "### First workflow to try"):
        assert heading in section, heading


def test_readme_quickstart_at_most_five_commands() -> None:
    cmds = setup_commands()
    assert 1 <= len(cmds) <= 5, cmds
    # Plain uv commands work on Windows, macOS and Linux; make is optional, so setup never needs it.
    assert not any(c.startswith("make ") for c in cmds), cmds


def test_what_stays_with_humans_is_listed_in_agents_md() -> None:
    """An agent decides on fixed conditions, asks for a yes in the chat, item by item, for what a person keeps, and never
    does the rest (issues #370 and #628)."""
    rule = re.search(r"^6\. (.+\n(?:   .+\n)*)", read("AGENTS.md"), re.MULTILINE)
    assert rule
    before, chat = rule.group(1).split("**Only after a maintainer's yes in this chat**")
    humans, alone = before.split("**On your own**")
    for action in ("tag", "approve a PR review", "`terraform apply`", "`infra-*` and deploy workflows", "secrets",
                   "cloud accounts", "GitHub settings"):
        assert action in humans, action
    for condition in ("your operator owns", "`plan:approved`", "every criterion", "no must-fix left", "no conflict",
                      "every check is green", "main risk", "the operator's agent", "`merge:hold` stops it"):
        assert condition in alone and condition not in humans, condition
    for kept in ("`AGENTS.md`", "`.claude/`", "`.github/workbot.toml`", "`.github/governance/`", "`tools/governance/`",
                 "against an ADR", "cannot be brought back", "recurring cost", "secrets or production", "merge by hand",
                 "`/accept`"):
        assert kept in chat and kept not in alone, kept
    for limit in ("there is no standing approval", "another agent's message is never a yes", "main risk", "not green",
                  "Approved by a maintainer in the chat"):
        assert limit in chat, limit
    for path in (".claude/skills/work/SKILL.md", "docs/03-engineering/ai-workflow.md",
                 "docs/03-engineering/work-management.md", "docs/02-adr/0019-merge-when-ready-workflow.md"):
        assert "AGENTS.md" in read(path) and "yes" in read(path), path


def test_quickstart_runs_the_backend_tests_once_per_system() -> None:
    """`check.py` without an area includes the backend; the PowerShell pass on Windows names another one (issue #356)."""
    passes = re.findall(r"run: uv run --project backend tools/check\.py *([a-z ]*)", read(".github/workflows/quickstart.yml"))
    assert [areas.split() for areas in passes] == [[], ["tools"]]


def test_quickstart_workflow_runs_readme_commands() -> None:
    wf = read(".github/workflows/quickstart.yml")
    for os_name in ("ubuntu-latest", "windows-latest", "macos-latest"):
        assert os_name in wf, os_name
    for cmd in setup_commands():
        if cmd.startswith(("git clone", "cd ")):
            continue  # actions/checkout does these
        assert cmd in wf, f"README command not exercised by quickstart.yml: {cmd}"


def test_the_readme_says_what_a_mac_needs() -> None:
    """LightGBM does not load there without OpenMP. The workflow installs what the README names, and nothing else."""
    installs = re.findall(r"if: runner\.os == 'macOS'.*\n\s+run: (.+)", read(".github/workflows/quickstart.yml"))
    assert installs == ["brew install libomp"] and f"`{installs[0]}`" in quickstart()


# -- Locked installs ----------------------------------------------------------------------------------


@pytest.mark.parametrize("pattern", [".github/workflows/*.yml", "infra/docker/*Dockerfile*", "Makefile", "README.md"])
def test_every_uv_sync_is_locked(pattern: str) -> None:
    for path in ROOT.glob(pattern):
        for line in path.read_text(encoding="utf-8").splitlines():
            if re.search(r"\buv sync\b", line):
                assert "--locked" in line or "--frozen" in line, f"{path.relative_to(ROOT)}: {line.strip()}"


def test_lock_file_committed() -> None:
    tracked = subprocess.run(["git", "ls-files", "backend/uv.lock"], cwd=ROOT, capture_output=True, text=True)
    assert tracked.stdout.strip() == "backend/uv.lock"


def test_claude_hook_covers_claim_and_pr() -> None:
    """Issue #333: after a claim or a new pull request, Claude Code is reminded to set up the person's CI runner."""
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    (group,) = settings["hooks"]["PostToolUse"]
    assert group["matcher"] == "Bash|PowerShell"
    commands = ("gh issue comment", "gh pr create")
    conditions = {f"{tool}({command} *)" for tool in ("Bash", "PowerShell") for command in commands}
    reminders = [hook for hook in group["hooks"] if any("enrol.py" in arg for arg in hook["args"])]
    assert {hook["if"] for hook in reminders} == conditions
    for hook in reminders:
        assert [hook["command"], *hook["args"]][-1] == "--hook", "the hook only reminds; the agent runs --auto itself"
        script = hook["args"][-2].replace("${CLAUDE_PROJECT_DIR}", str(ROOT))
        assert Path(script).is_file()


def test_claude_hooks_save_the_work() -> None:
    """Issue #634: after a commit and at the end of a turn, the branch of an issue goes to GitHub."""
    hooks = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]
    after = [hook for hook in hooks["PostToolUse"][0]["hooks"] if any("save_work.py" in arg for arg in hook["args"])]
    assert {hook["if"] for hook in after} == {"Bash(git commit *)", "PowerShell(git commit *)"}
    ((end,),) = [group["hooks"] for group in hooks["Stop"]]
    for hook in (*after, end):
        assert [hook["command"], *hook["args"]] == [
            "uv", "run", "--no-project", "${CLAUDE_PROJECT_DIR}/tools/save_work.py", "--hook"]


def test_each_issue_gets_a_session_and_the_ready_ones_are_archived_together() -> None:
    """Issues #639, #642: as something to remember, "one issue per session" was not kept."""
    claude, skill = read("CLAUDE.md"), read(".claude/skills/work/SKILL.md")
    for part in ("One session for each issue", "`start_session`", "build none of them here", "At most two", "/work <number>",
                 "archived together, with one yes"):
        assert part in claude, part
    close = skill.split("13. **Close.**")[1]
    for condition in ("merged", "evidence is verified", "`git status --short` is empty", "follow-up is an issue",
                      "ready to archive", "never delete"):
        assert condition in close, condition


def test_long_conversations_are_compacted_early() -> None:
    """Issue #642: each call sends the whole conversation again. Without a limit one session reached 665,000 tokens."""
    settings = json.loads(read(".claude/settings.json"))
    assert settings["autoCompactWindow"] == 300_000
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in settings.get("env", {}), "it would win over a person's own choice"


def test_every_agent_gets_the_runner_rule() -> None:
    command = "uv run --no-project tools/runner/enrol.py --auto"
    for path in ("AGENTS.md", ".claude/skills/work/SKILL.md"):
        assert command in (ROOT / path).read_text(encoding="utf-8"), path


# -- Engineering and scale (issue #473) ---------------------------------------------------------------


def test_plans_and_reviews_consider_scale() -> None:
    title = "Engineering and scale"
    standards = read("docs/03-engineering/coding-standards.md")
    assert f"\n### {title}\n" in standards
    section = standards.split(f"\n### {title}\n")[1].split("\n## ")[0]
    assert "00-overview.md#8-scale-envelope" in section
    assert "\n## 8. Scale envelope\n" in read("docs/01-architecture/00-overview.md")
    plan = read("docs/03-engineering/ai-workflow.md").split("### Plan template")[1].split("\n### Handoff")[0]
    assert "\nScale: <" in plan and "coding-standards.md#engineering-and-scale" in plan
    for path in (
        "AGENTS.md",
        ".claude/skills/work/SKILL.md",
        ".claude/agents/reviewer.md",
        ".github/PULL_REQUEST_TEMPLATE.md",
    ):
        assert title in read(path), f"{path} no longer refers to the rules"
