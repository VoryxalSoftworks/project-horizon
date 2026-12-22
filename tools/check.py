"""Run the repository's checks quietly and print only what fails.

The one command for people, agents and `make check`:

    uv run --project backend tools/check.py --changed  # only what this branch changes: before a push
    uv run --project backend tools/check.py            # every area
    uv run --project backend tools/check.py backend    # one area: backend, tools, web, infra, docs, agent

Exit code 0 when every check that could run passed. A check whose tool is not installed
(terraform, docker, lychee, pnpm, go, golangci-lint) is reported as skipped; CI always runs it.

`--changed` compares the files here, committed or not, with where the branch left `origin/main`. It runs the areas
those files can affect, as `ci` does (tools/ci_scope.py), and of the backend's unit tests only the files that changed,
import a changed module or name a changed file. A test reached only through other modules is left to `ci`, which
runs them all on the pull request (issue #380).

The list grows with each new area. A check may carry a guard: `web` runs only once the pnpm workspace
has a package (apps/*, packages/*), and then runs each package's `lint`, `typecheck` and `test`
scripts. `agent` checks the Go Bridge Agent (apps/bridge-agent): vet, tests and golangci-lint.
"""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_scope  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
AGENT = ROOT / "apps" / "bridge-agent"
TAIL = 30  # lines of output shown for a failing check
# The unit tests in one process per processor, four at most: each one takes about half a gigabyte.
PARALLEL = ["-n", "logical", "--maxprocesses", "4", "--dist", "loadfile"]


FEW = 10  # test files that one process runs; more get PARALLEL
NO_TESTS = 5  # pytest's exit code when it ran none: the chosen files hold only integration tests
JOBS = {"backend": "backend", "web": "web", "infra": "infra", "agent": "bridge-agent"}  # area -> its `ci` job


def has_web_packages(root: Path = ROOT) -> bool:
    """True once the pnpm workspace has a member (pnpm-workspace.yaml: apps/*, packages/*)."""
    return any(root.glob("apps/*/package.json")) or any(root.glob("packages/*/package.json"))


def always(root: Path = ROOT) -> bool:
    return True


Guard = Callable[[Path], bool]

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
        print(f"skip {name}: nothing to check yet ({guard.__name__} is false)")
        return "skipped"
    if shutil.which(cmd[0]) is None:
        print(f"skip {name}: `{cmd[0]}` not installed (CI runs it)")
        return "skipped"
    proc = subprocess.run(cmd, check=False, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode == 0 or (name == "touched tests" and proc.returncode == NO_TESTS):
        return "ok"
    out = (proc.stdout + proc.stderr).strip().splitlines()
    print(f"FAIL {name}: {' '.join(cmd)}  (in {cwd.relative_to(ROOT) or '.'})")
    print("\n".join(out[-TAIL:]))
    return "failed"


def changed_files(root: Path = ROOT) -> list[str]:
    """What differs from the commit where this branch left origin/main: committed, uncommitted and new files."""
    base = ci_scope.git(root, "merge-base", "origin/main", "HEAD")
    listed = [ci_scope.git(root, "-c", "core.quotepath=off", *args) for args in (
        ("diff", "--name-only", "--no-renames", base), ("ls-files", "--others", "--exclude-standard"))]
    return sorted({name for names in listed for name in names.splitlines()})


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


def touched_tests(changed: Iterable[str], root: Path = ROOT) -> list[str] | None:
    """The backend's test files that the changes touch, relative to backend/. None when all of them may be."""
    files = [PurePosixPath(name) for name in changed]
    if any(name.name == "conftest.py" or str(name) in ("backend/pyproject.toml", "backend/uv.lock") for name in files):
        return None
    modules, words = set(), set()
    for name in files:
        if name.suffix == ".py" and name.is_relative_to("backend/src"):
            module = name.relative_to("backend/src").with_suffix("")
            modules.add(".".join(module.parent.parts if module.name == "__init__" else module.parts))
        elif name.suffix == ".py" and name.is_relative_to("backend/tests"):
            words.add(name.stem)  # a helper: tests import it by several paths
        else:
            words.add(name.name)
    backend, chosen = root / "backend", []
    for test in sorted([*backend.glob("tests/**/test_*.py"), *backend.glob("src/horizon/modules/**/test_*.py")]):
        source = test.read_text(encoding="utf-8")
        own = PurePosixPath(test.relative_to(root).as_posix())
        if own in files or any(word in source for word in words) or modules & imports(source):
            chosen.append(test.relative_to(backend).as_posix())
    return chosen


def only_changed(areas: list[str]) -> tuple[list[str], dict[str, list[tuple[str, list[str], Path, Guard]]]]:
    """The areas and checks for this branch's changes, said out loud."""
    changed = changed_files()
    chosen = [area for area in areas_of(changed) if area in areas] if changed else []
    print(f"changed: {len(changed)} file(s) against origin/main -> {', '.join(chosen) or 'nothing to check'}")
    checks = {area: CHECKS[area] for area in chosen}
    if "backend" in checks and (tests := touched_tests(changed)) is not None:
        print(f"unit tests: {len(tests)} file(s) touched; `ci` runs the rest")
        command = ["uv", "run", "pytest", "-q", "-x", "--no-header", *(PARALLEL if len(tests) > FEW else []), *tests]
        others = [check for check in CHECKS["backend"] if check[0] != "pytest"]
        checks["backend"] = [*others, *([("touched tests", command, BACKEND, always)] if tests else [])]
    return chosen, checks


def main(argv: list[str]) -> int:
    quick = "--changed" in argv
    argv = [arg for arg in argv if arg != "--changed"]
    areas = argv or list(CHECKS)
    unknown = [a for a in areas if a not in CHECKS]
    if unknown:
        print(f"unknown area {unknown}; choose from {list(CHECKS)}")
        return 2
    start, results, checks = time.monotonic(), [], CHECKS
    if quick:
        try:
            areas, checks = only_changed(areas)
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"the changes are unknown, so everything runs: {exc}")
    for area in areas:
        for name, cmd, cwd, guard in checks[area]:
            results.append(run(name, cmd, cwd, guard))
    failed, skipped = results.count("failed"), results.count("skipped")
    verdict = "FAILED" if failed else "PASSED"
    print(f"{verdict}: {results.count('ok')} ok, {failed} failed, {skipped} skipped ({time.monotonic() - start:.0f}s)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
