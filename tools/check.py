"""Run the repository's checks quietly and print only what fails.

The one command for people, agents and `make check`:

    uv run --project backend tools/check.py --changed  # only what this branch changes: before a push
    uv run --project backend tools/check.py            # every area
    uv run --project backend tools/check.py backend    # one area: backend, tools, web, infra, docs, agent

Exit code 0 when every check that could run passed. A check whose tool is not installed
(terraform, docker, lychee, pnpm, go, golangci-lint) is reported as skipped; CI always runs it.

`--changed` compares the files here, committed or not, with where the branch left `origin/main`. It runs the areas
those files can affect, as `ci` does (tools/ci_scope.py), and of the backend's unit tests only the files that changed,
import a changed module or test helper, or name a changed file. A test reached only through other modules is left to `ci`, and so is
one marked `slow` unless the branch changes its file: `ci` runs them all on the pull request (issues #380 and #411).
Tests marked `whole` compare the whole project with a list, such as the tables that retention knows. A new table, queue
or column fails them from afar, so any backend change runs them (issue #558). Those of the database need part of the
local stack, and are skipped while it is not up.
When the branch changes the API contract, it is also compared with the one where the branch left `origin/main`, as `ci`
does (tools/api_breaking.py): a break fails unless the version moved. That needs Docker (issue #648).

The checks run at the same time, `AT_ONCE` of them, and the last lines say which took longest.

The list grows with each new area. A check may carry a guard: `web` runs only once the pnpm workspace
has a package (apps/*, packages/*), and then runs each package's `lint`, `typecheck` and `test`
scripts. `agent` checks the Go Bridge Agent (apps/bridge-agent): vet, tests and golangci-lint.
"""

from __future__ import annotations

import ast
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import api_breaking  # noqa: E402
import ci_scope  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
AGENT = ROOT / "apps" / "bridge-agent"
TAIL = 30  # lines of output shown for a failing check
# The unit tests in one process per processor, four at most: each one takes about half a gigabyte.
PARALLEL = ["-n", "logical", "--maxprocesses", "4", "--dist", "loadfile"]


AT_ONCE = 3  # checks at the same time: a 16 GB PC holds them and the local stack
FEW = 10  # test files that one process runs; more get PARALLEL
NO_TESTS = 5  # pytest's exit code when it ran none: the chosen files hold only integration tests
UNIT = ["uv", "run", "pytest", "-q", "-x", "--no-header"]
QUICK = ["-m", "not integration and not slow"]
CHANGED, TOUCHED = "changed tests", "touched tests"
WHOLE, WHOLE_STACK = "whole-project tests", "whole-project tests of the stack"
API_BREAKING = "api-breaking"
WHOLE_MARK = "pytest.mark.whole"
# What the marked integration tests reach, by the port that infra/docker/compose.yaml gives it here.
STACK = {"postgres": 5432, "clickhouse": 8123, "minio": 9900, "temporal": 7233}
# Where the project's own version is written: every module could import it, and moving it is no reason for their tests.
OWN_VERSION = {"backend/src/horizon/__init__.py": re.compile(r'(\n__version__ = )"[^"]*"')}
JOBS = {"backend": "backend", "web": "web", "infra": "infra", "agent": "bridge-agent"}  # area -> its `ci` job


def has_web_packages(root: Path = ROOT) -> bool:
    """True once the pnpm workspace has a member (pnpm-workspace.yaml: apps/*, packages/*)."""
    return any(root.glob("apps/*/package.json")) or any(root.glob("packages/*/package.json"))


def always(root: Path = ROOT) -> bool:
    return True


def answers(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def stack_is_up(root: Path = ROOT) -> bool:
    return all(answers(port) for port in STACK.values())


def docker_runs(root: Path = ROOT) -> bool:
    return api_breaking.docker_runs()


Guard = Callable[[Path], bool]
START_STACK = f"`docker compose -f infra/docker/compose.yaml up -d --wait {' '.join(STACK)}` first (CI runs it)"
WHY_NOT: dict[Guard, str] = {stack_is_up: START_STACK, docker_runs: "Docker is not running (CI runs it)"}

CHECKS: dict[str, list[tuple[str, list[str], Path, Guard]]] = {
    "backend": [
        ("ruff", ["uv", "run", "ruff", "check", "-q", "."], BACKEND, always),
        ("format", ["uv", "run", "ruff", "format", "--check", "-q", "."], BACKEND, always),
        ("mypy", ["uv", "run", "mypy", "--no-error-summary", "src"], BACKEND, always),
        ("import-linter", ["uv", "run", "lint-imports", "--no-cache"], BACKEND, always),
        ("pytest", ["uv", "run", "pytest", "-q", "-x", "--no-header", *PARALLEL], BACKEND, always),
    ],
    "tools": [
        ("tools", ["uv", "run", "--project", "backend", "python", "-m", "pytest", "-q", "-x", "--no-header",
                   "tools"], ROOT, always),
    ],
    "web": [
        ("web-lint", ["pnpm", "-r", "--if-present", "run", "lint"], ROOT, has_web_packages),
        ("web-typecheck", ["pnpm", "-r", "--if-present", "run", "typecheck"], ROOT, has_web_packages),
        ("web-test", ["pnpm", "-r", "--if-present", "run", "test"], ROOT, has_web_packages),
    ],
    "infra": [
        ("terraform-fmt", ["terraform", "fmt", "-check", "-recursive", "infra/terraform"], ROOT, always),
        ("compose-config", ["docker", "compose", "-f", "infra/docker/compose.yaml", "config", "-q"], ROOT, always),
    ],
    "docs": [
        ("links", ["lychee", "--offline", "--no-progress", "./**/*.md"], ROOT, always),
    ],
    "agent": [
        ("go-vet", ["go", "vet", "./..."], AGENT, always),
        ("go-test", ["go", "test", "./..."], AGENT, always),
        ("golangci-lint", ["golangci-lint", "run"], AGENT, always),  # gofmt and gosec included
    ],
}


def run(name: str, cmd: list[str], cwd: Path, guard: Guard) -> str:
    """Return 'ok', 'skipped' or 'failed'; print output only on failure."""
    if not guard(ROOT):
        why = WHY_NOT.get(guard, f"nothing to check yet ({guard.__name__} is false)")
        print(f"skip {name}: {why}")
        return "skipped"
    if shutil.which(cmd[0]) is None:
        print(f"skip {name}: `{cmd[0]}` not installed (CI runs it)")
        return "skipped"
    proc = subprocess.run(cmd, check=False, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode == 0 or (name in (CHANGED, TOUCHED) and proc.returncode == NO_TESTS):
        return "ok"
    out = (proc.stdout + proc.stderr).strip().splitlines()
    print("\n".join([f"FAIL {name}: {' '.join(cmd)}  (in {cwd.relative_to(ROOT) or '.'})", *out[-TAIL:]]))
    return "failed"


def changed_files(root: Path = ROOT) -> list[str]:
    """What differs from the commit where this branch left origin/main: committed, uncommitted and new files."""
    base = ci_scope.git(root, "merge-base", "origin/main", "HEAD")
    listed = [ci_scope.git(root, "-c", "core.quotepath=off", *args) for args in (
        ("diff", "--name-only", "--no-renames", base), ("ls-files", "--others", "--exclude-standard"))]
    return sorted({name for names in listed for name in names.splitlines()})


def without_own_version(changed: list[str], root: Path = ROOT) -> list[str]:
    """The files but those in which only the project's own version differs from where the branch left origin/main."""
    base = ci_scope.git(root, "merge-base", "origin/main", "HEAD").strip()

    def moved_only(name: str) -> bool:
        if name not in OWN_VERSION or not (root / name).is_file():
            return False
        before, now = ci_scope.git(root, "show", f"{base}:{name}"), (root / name).read_text(encoding="utf-8")
        return OWN_VERSION[name].sub(r"\1", before).strip() == OWN_VERSION[name].sub(r"\1", now).strip()

    return [name for name in changed if not moved_only(name)]


def areas_of(changed: list[str]) -> list[str]:
    """The areas the files can affect. `tools` always runs, as in `ci`: it reads the whole repository, in seconds."""
    affected = {area for area, job in JOBS.items() if ci_scope.runs(job, changed)}
    if any(name.endswith(".md") for name in changed):
        affected.add("docs")
    return [area for area in CHECKS if area in affected or area == "tools"]


def imports(source: str) -> set[str]:
    """Every dotted name the source imports: `from a.b import c` gives `a.b` and `a.b.c`."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def unit_test_files(root: Path = ROOT) -> list[str]:
    """The backend's test files, relative to backend/. Some hold only integration tests."""
    backend = root / "backend"
    found = sorted([*backend.glob("tests/**/test_*.py"), *backend.glob("src/horizon/modules/**/test_*.py")])
    return [test.relative_to(backend).as_posix() for test in found]


def touched_tests(changed: Iterable[str], root: Path = ROOT) -> list[str] | None:
    """The backend's test files that the changes touch, relative to backend/. None when all of them may be."""
    files = [PurePosixPath(name) for name in changed]
    if any(name.name == "conftest.py" or str(name) in ("backend/pyproject.toml", "backend/uv.lock") for name in files):
        return None
    modules, words, helpers = set(), set(), set()
    for name in files:
        if name.suffix == ".py" and name.is_relative_to("backend/src"):
            module = name.relative_to("backend/src").with_suffix("")
            modules.add(".".join(module.parent.parts if module.name == "__init__" else module.parts))
        elif name.suffix == ".py" and name.is_relative_to("backend/tests"):  # a helper: tests import it by several paths
            path = name.relative_to("backend").with_suffix("").parts
            modules.update(".".join(path[start:]) for start in range(len(path)))
            helpers.add(name.name)
        else:
            words.add(name.name)
    named = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, sorted(helpers)))})") if helpers else None
    chosen = []
    for test in unit_test_files(root):
        source = (root / "backend" / test).read_text(encoding="utf-8")
        own = PurePosixPath("backend", test)
        if (own in files or any(word in source for word in words) or (named and named.search(source))
                or modules & imports(source)):
            chosen.append(test)
    return chosen


def whole_tests(root: Path = ROOT) -> tuple[list[str], list[str]]:
    """The files that hold tests marked `whole`, relative to backend/: those with unit tests, then those with
    integration tests."""
    unit, stack = [], []
    for test in unit_test_files(root):
        source = (root / "backend" / test).read_text(encoding="utf-8")
        if WHOLE_MARK in source:
            (stack if "mark.integration" in source or "/migrations/" in test else unit).append(test)
    return unit, stack


def slow_tests(files: Iterable[str], root: Path = ROOT) -> int:
    """How many tests of these files, relative to backend/, are marked `slow`: a parametrized one counts once."""
    count = 0
    for name in files:
        tree = ast.parse((root / "backend" / name).read_text(encoding="utf-8"))
        whole = any(isinstance(node, ast.Assign) and "pytestmark" in ast.unparse(node.targets[0])
                    and "mark.slow" in ast.unparse(node.value) for node in tree.body)
        tests = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")]
        count += sum(whole or any("mark.slow" in ast.unparse(mark) for mark in test.decorator_list) for test in tests)
    return count


def only_changed(areas: list[str]) -> tuple[list[str], dict[str, list[tuple[str, list[str], Path, Guard]]]]:
    """The areas and checks for this branch's changes, said out loud."""
    changed = changed_files()
    chosen = [area for area in areas_of(changed) if area in areas] if changed else []
    print(f"changed: {len(changed)} file(s) against origin/main -> {', '.join(chosen) or 'nothing to check'}")
    checks = {area: CHECKS[area] for area in chosen}
    if "backend" in checks:
        tests, every = touched_tests(without_own_version(changed)), unit_test_files()
        own = [test for test in every if f"backend/{test}" in changed]  # whole, slow tests included
        others = [test for test in (every if tests is None else tests) if test not in own]
        why = "every file, as dependencies or the test setup changed" if tests is None else (
            f"{len(own) + len(others)} file(s) touched, {len(own)} of them changed here")
        print(f"unit tests: {why}; `ci` runs the rest, and {slow_tests(others)} slow test(s) of these")
        # Every file is given as none: pytest's own order decides which `conftest` a test imports by name.
        chosen_tests = [(name, [*UNIT, *marks, *(PARALLEL if len(files) > FEW else []), *named])
                        for name, marks, files, named in (
                            (CHANGED, [], own, own), (TOUCHED, QUICK, others, [] if tests is None else others)) if files]
        static = [check for check in CHECKS["backend"] if check[0] != "pytest"]
        unit, stack = whole_tests()
        # Without -x: each failure is another list to complete.
        listed = ["uv", "run", "pytest", "-q", "--no-header", "-m"]
        whole = [(WHOLE, [*listed, "whole and not integration", *unit], BACKEND, always),
                 (WHOLE_STACK, [*listed, "whole", *stack], BACKEND, stack_is_up)]
        checks["backend"] = [*static, *((name, command, BACKEND, always) for name, command in chosen_tests), *whole]
        if api_breaking.CONTRACT in changed:
            checks["backend"].append((API_BREAKING, ["uv", "run", "--no-project", "python", "tools/api_breaking.py"],
                                      ROOT, docker_runs))
    return chosen, checks


def main(argv: list[str]) -> int:
    quick = "--changed" in argv
    argv = [arg for arg in argv if arg != "--changed"]
    areas = argv or list(CHECKS)
    unknown = [a for a in areas if a not in CHECKS]
    if unknown:
        print(f"unknown area {unknown}; choose from {list(CHECKS)}")
        return 2
    start, results, checks = time.monotonic(), {}, CHECKS
    if quick:
        try:
            areas, checks = only_changed(areas)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"the changes are unknown, so everything runs: {exc}")

    def timed(check: tuple[str, list[str], Path, Guard]) -> tuple[str, str, float]:
        began = time.monotonic()
        return check[0], run(*check), time.monotonic() - began

    with ThreadPoolExecutor(AT_ONCE) as pool:
        for done in as_completed([pool.submit(timed, check) for area in areas for check in checks[area]]):
            name, result, took = done.result()
            results[name] = (result, took)
    outcomes = [result for result, _ in results.values()]
    failed, skipped = outcomes.count("failed"), outcomes.count("skipped")
    longest = sorted(((took, name) for name, (result, took) in results.items() if result != "skipped"), reverse=True)
    print("took: " + ", ".join(f"{name} {took:.0f}s" for took, name in longest))
    verdict = "FAILED" if failed else "PASSED"
    print(f"{verdict}: {outcomes.count('ok')} ok, {failed} failed, {skipped} skipped ({time.monotonic() - start:.0f}s)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
