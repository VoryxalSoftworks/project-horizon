"""Run the repository's checks quietly and print only what fails.

The one command for people, agents and `make check`:

    uv run --project backend tools/check.py            # every area
    uv run --project backend tools/check.py backend    # one area: backend, tools, web, infra, docs, agent

Exit code 0 when every check that could run passed. A check whose tool is not installed
(terraform, docker, lychee, pnpm, go, golangci-lint) is reported as skipped; CI always runs it.

The list grows with each new area. A check may carry a guard: `web` runs only once the pnpm workspace
has a package (apps/*, packages/*), and then runs each package's `lint`, `typecheck` and `test`
scripts. `agent` checks the Go Bridge Agent (apps/bridge-agent): vet, tests and golangci-lint.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
AGENT = ROOT / "apps" / "bridge-agent"
TAIL = 30  # lines of output shown for a failing check
# The unit tests in one process per processor, four at most: each one takes about half a gigabyte.
PARALLEL = ["-n", "logical", "--maxprocesses", "4", "--dist", "loadfile"]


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
    if proc.returncode == 0:
        return "ok"
    out = (proc.stdout + proc.stderr).strip().splitlines()
    print(f"FAIL {name}: {' '.join(cmd)}  (in {cwd.relative_to(ROOT) or '.'})")
    print("\n".join(out[-TAIL:]))
    return "failed"


def main(argv: list[str]) -> int:
    areas = argv or list(CHECKS)
    unknown = [a for a in areas if a not in CHECKS]
    if unknown:
        print(f"unknown area {unknown}; choose from {list(CHECKS)}")
        return 2
    start, results = time.monotonic(), []
    for area in areas:
        for name, cmd, cwd, guard in CHECKS[area]:
            results.append(run(name, cmd, cwd, guard))
    failed, skipped = results.count("failed"), results.count("skipped")
    verdict = "FAILED" if failed else "PASSED"
    print(f"{verdict}: {results.count('ok')} ok, {failed} failed, {skipped} skipped ({time.monotonic() - start:.0f}s)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
