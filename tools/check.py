"""Run the repository's checks quietly and print only what fails.

The one command for people, agents and (later) `make check`:

    uv run --project backend tools/check.py            # every area
    uv run --project backend tools/check.py backend    # one area: backend, workbot, infra, docs

Exit code 0 when every check that could run passed. A check whose tool is not installed
(terraform, lychee) is reported as skipped; CI always runs it.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
TAIL = 30  # lines of output shown for a failing check

CHECKS: dict[str, list[tuple[str, list[str], Path]]] = {
    "backend": [
        ("ruff", ["uv", "run", "ruff", "check", "-q", "."], BACKEND),
        ("format", ["uv", "run", "ruff", "format", "--check", "-q", "."], BACKEND),
        ("mypy", ["uv", "run", "mypy", "--no-error-summary", "src"], BACKEND),
        ("pytest", ["uv", "run", "pytest", "-q", "-x", "--no-header"], BACKEND),
    ],
    "workbot": [
        ("workbot", ["uv", "run", "--project", "backend", "python", "-m", "pytest", "-q", "-x", "--no-header",
                     "tools/workbot"], ROOT),
    ],
    "infra": [
        ("terraform-fmt", ["terraform", "fmt", "-check", "-recursive", "infra/terraform"], ROOT),
    ],
    "docs": [
        ("links", ["lychee", "--offline", "--no-progress", "./**/*.md"], ROOT),
    ],
}


def run(name: str, cmd: list[str], cwd: Path) -> str:
    """Return 'ok', 'skipped' or 'failed'; print output only on failure."""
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
        for name, cmd, cwd in CHECKS[area]:
            results.append(run(name, cmd, cwd))
    failed, skipped = results.count("failed"), results.count("skipped")
    verdict = "FAILED" if failed else "PASSED"
    print(f"{verdict}: {results.count('ok')} ok, {failed} failed, {skipped} skipped ({time.monotonic() - start:.0f}s)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
