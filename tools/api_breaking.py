"""Compare `api/openapi.yaml` with the one at another commit, and fail a break that leaves the version where it was.

    uv run --no-project python tools/api_breaking.py            # with where this branch left origin/main
    uv run --no-project python tools/api_breaking.py <commit>   # with that commit: `ci`, with the base of the PR

The one definition of this comparison (09-api-design §1, issues #79 and #648): the `backend` job of `ci` and
`tools/check.py --changed` both run this file. oasdiff compares, in Docker. Exit code 0 when nothing breaks or the
version moved with it (major, or minor before 1.0), and 1 when it has to move. Anything else is a fault of the tool.
Standard library only.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = "api/openapi.yaml"
IMAGE = "tufin/oasdiff:v1.43.0@sha256:ffd1d130c021f7bbde609ae96a2e037a2dba9ca765027aeb4b42a721f3ff4214"
BREAKS = 1  # oasdiff compared them, and the version has to move
FAULT = 2  # nothing was compared
MOVE_IT = (
    "This breaks the API, so its version has to move: raise the minor number of __version__ in "
    "backend/src/horizon/__init__.py, then run 'uv run --project backend python -m horizon.entrypoints.openapi'"
)


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout


def contract_at(root: Path, commit: str) -> str | None:
    """The contract there, or None when that commit has none. A commit that is not here is an error."""
    sha = git(root, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
    if not git(root, "ls-tree", "--name-only", sha, "--", CONTRACT).strip():
        return None
    return git(root, "show", f"{sha}:{CONTRACT}")


def where_it_left_main(root: Path) -> str:
    """That commit, or the one of `main` being joined while that merge is not committed (tools/join_main.py)."""
    joining = subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=root, check=False,
                             stdout=subprocess.PIPE, encoding="utf-8").stdout.strip()
    if joining and git(root, "merge-base", "origin/main", joining).strip() == joining:
        return joining
    return git(root, "merge-base", "origin/main", "HEAD").strip()


def docker_runs() -> bool:
    try:
        # It asks the server: the client alone may answer `docker info`.
        return subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], check=False,
                              capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def oasdiff(base: str, head: str) -> int:
    # RUNNER_TEMP, in `ci`, is a folder that Docker can mount.
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as folder:
        Path(folder).chmod(0o755)  # the user of the image reads it
        for name, text in (("base", base), ("head", head)):
            Path(folder, f"openapi-{name}.yaml").write_text(text, encoding="utf-8", newline="\n")
        return subprocess.run(
            ["docker", "run", "--rm", "-v", f"{folder}:/specs:ro", IMAGE, "breaking", "/specs/openapi-base.yaml",
             "/specs/openapi-head.yaml", "--fail-on", "MISSING-VERSION-BUMP"], check=False).returncode


def compare(root: Path, commit: str) -> int:
    base = contract_at(root, commit)
    if base is None:
        print(f"{commit} has no API contract yet: nothing to compare with")
        return 0
    if not docker_runs():  # its client would exit with 1 too, as if oasdiff had found a break
        print("the API contracts were not compared: Docker is not running", file=sys.stderr)
        return FAULT
    code = oasdiff(base, (root / CONTRACT).read_text(encoding="utf-8"))
    if code == BREAKS:
        print(("::error::" if os.environ.get("GITHUB_ACTIONS") else "") + MOVE_IT, file=sys.stderr)
    return code


def main(argv: list[str]) -> int:
    if len(argv) > 1 or not all(argv):  # an empty commit is a fault of the caller, not the default
        print(__doc__, file=sys.stderr)
        return FAULT
    try:
        return compare(ROOT, argv[0] if argv else where_it_left_main(ROOT))
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"the API contracts were not compared: {error}", file=sys.stderr)
        return FAULT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
