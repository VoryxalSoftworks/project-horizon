"""Join `main` into the branch you are on, and settle what a machine can (issue #630).

    uv run --no-project tools/join_main.py            # merges origin/main, without a commit
    uv run --no-project tools/join_main.py --finish   # after you resolved the rest: the last two steps again

It settles, and stages:

- the contracts and their clients: made again from the code, once no other conflict is left;
- the table of how long each store keeps its data: its rows are made again from `horizon.core.retention`, once no other
  conflict is left. A conflict elsewhere in that document stays yours;
- the version of the backend: that of `main`, one minor higher when the branch had moved it;
- the table of test times and the catalogues of texts, when both sides added keys. A key that both changed stays
  yours to decide;
- the backlog of the roadmap, when both sides added items at the same place;
- new migrations of the branch: behind the last one of `main`, in their order, and with file names that sort after it.

Every other conflict stays as git left it and is listed, with the places that still name an old parent or file. It
wants a clean tree, makes no commit and pushes nothing: read `git diff --cached origin/main`, run the checks, then
commit.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

MAIN = "origin/main"
VERSION = "backend/src/horizon/__init__.py"
VERSIONS = "backend/migrations/versions"
TIMES = "backend/tests/integration_times.json"
CATALOGUE = re.compile(r"apps/[^/]+/src/i18n/[^/]+\.json")
BACKLOG = re.compile(r"\.github/roadmap/backlog/[^/]+\.toml")
RETENTION = "docs/01-architecture/02-data-platform.md"
# Each contract with the module that writes it, its client and the package that generates that.
CONTRACTS = (
    ("api/openapi.yaml", "horizon.entrypoints.openapi", "packages/api-client-ts/src/schema.ts",
     "packages/api-client-ts"),
    ("api/console.openapi.yaml", "horizon_console.openapi", "apps/console/src/api/schema.ts", "apps/console"),
    ("api/portal.openapi.yaml", "horizon_portal.openapi", "apps/portal/src/api/schema.ts", "apps/portal"),
)
GENERATED = {path for contract, _, client, _ in CONTRACTS for path in (contract, client) if path}
_REVISION = re.compile(r'^(revision|down_revision)\b[^=\n]*= *"([0-9a-f]+)"', re.MULTILINE)
_CONFLICT = re.compile(
    r"^<{7} [^\n]*\n(?P<ours>.*?)^\|{7} [^\n]*\n(?P<base>.*?)^={7}\n(?P<theirs>.*?)^>{7} [^\n]*\n",
    re.MULTILINE | re.DOTALL,
)
# The rows of the retention table: what is between its head and the closing marker.
_ROWS = re.compile(
    r"(?P<head>^<!-- retention -->\n\|[^\n]*\n\|[-|]+\n)(?P<rows>.*?)(?P<end>^<!-- /retention -->$)",
    re.MULTILINE | re.DOTALL,
)
_ANY_CONFLICT = re.compile(r"^<{7} [^\n]*\n.*?^={7}\n(?P<theirs>.*?)^>{7} [^\n]*\n", re.MULTILINE | re.DOTALL)
_MARK = re.compile(r"^(<{7}|\|{7}|={7}|>{7})( |$)", re.MULTILINE)
_STAMP = re.compile(r"^(\d{8}_\d{4})_(.+\.py)$")


class NotNow(Exception):
    """Nothing was changed, and why."""


@dataclass(frozen=True, slots=True)
class Migration:
    name: str  # its file name
    revision: str
    parent: str | None


def git(root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], check=False, capture_output=True, text=True,
                          encoding="utf-8")
    if done.returncode not in ok:
        raise RuntimeError(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def at(root: Path, commit: str, path: str) -> str:
    """The file there, or nothing when it is not."""
    return git(root, "show", f"{commit}:{path}", ok=(0, 128))


def unmerged(root: Path) -> list[str]:
    return git(root, "diff", "--name-only", "--diff-filter=U").splitlines()


def settle(root: Path, path: str, text: str) -> None:
    (root / path).write_text(text, encoding="utf-8", newline="\n")
    git(root, "add", "--", path)


# ---- texts and times ---------------------------------------------------------------------------------------- #


def merged_keys(base: Mapping[str, object], ours: Mapping[str, object], theirs: Mapping[str, object]
                ) -> dict[str, object] | None:
    """The three sides as one, in the order of `main`, with each key of ours behind the one it followed. None when both
    sides changed the same key, each in its way."""
    gone = object()
    found: dict[str, object] = {}
    for key in {**theirs, **ours}:
        before, mine, other = (side.get(key, gone) for side in (base, ours, theirs))
        if mine != other and before not in (mine, other):
            return None
        value = other if mine == before else mine
        if value is not gone:
            found[key] = value
    order = [key for key in theirs if key in found]
    last = None
    for key in ours:
        if key in found:
            if key not in theirs:
                order.insert(order.index(last) + 1 if last in order else 0, key)
            last = key
    return {key: found[key] for key in order}


def settle_keys(root: Path, path: str, base: str) -> bool:
    sides = [json.loads(at(root, commit, path) or "{}") for commit in (base, "HEAD", "MERGE_HEAD")]
    merged = merged_keys(*sides)
    if merged is None:
        return False
    settle(root, path, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    return True


def merged_items(marked: str) -> str | None:
    """A text with conflicts in git's `diff3` style, with what `main` added before what we did. None when one of them is
    about lines that were there before."""
    if any(found["base"].strip() for found in _CONFLICT.finditer(marked)):
        return None
    return _CONFLICT.sub(lambda found: f"{found['theirs'].rstrip()}\n\n{found['ours'].lstrip()}", marked)


def settle_items(root: Path, path: str, base: str) -> bool:
    with tempfile.TemporaryDirectory() as folder:
        sides = []
        for commit in ("HEAD", base, "MERGE_HEAD"):
            sides.append(str(Path(folder, commit)))
            Path(folder, commit).write_text(at(root, commit, path), encoding="utf-8", newline="\n")
        merged = merged_items(git(root, "merge-file", "-p", "--diff3", *sides, ok=tuple(range(128))))
    if merged is None:
        return False
    tomllib.loads(merged)
    settle(root, path, merged)
    return True


# ---- the retention table ------------------------------------------------------------------------------------ #


def with_rows_of_main(text: str) -> str | None:
    """The document with the conflicts inside the rows of the table settled as `main` has them, until `generate`
    makes the rows again. Any other conflict is as it was. None when there is none to settle there."""
    found = _ROWS.search(text)
    if found is None:
        return None
    rows = _ANY_CONFLICT.sub(lambda conflict: conflict["theirs"], found["rows"])
    one_sided = _MARK.search(rows) is not None  # a conflict that begins or ends outside the rows
    if rows == found["rows"] or one_sided or any(
        not _MARK.match(line) and not line.startswith("|") for line in found["rows"].splitlines()
    ):
        return None
    return text[: found.start("rows")] + rows + text[found.end("rows") :]


def settle_rows(root: Path) -> bool:
    """Whether the document has no conflict left. With one left it is not staged, so git still lists it."""
    text = with_rows_of_main((root / RETENTION).read_text(encoding="utf-8"))
    if text is None:
        return False
    if _MARK.search(text) is None:
        settle(root, RETENTION, text)
        return True
    (root / RETENTION).write_text(text, encoding="utf-8", newline="\n")
    return False


def declared_rows(root: Path) -> list[list[str]]:
    code = "import json; from horizon.core.retention import documented; print(json.dumps(documented()))"
    done = subprocess.run(["uv", "run", "--project", "backend", "python", "-c", code], cwd=root, check=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, encoding="utf-8")
    return json.loads(done.stdout)


def with_rows(text: str, rows: list[list[str]]) -> str:
    """The document with these rows in the table, and the rest as it is."""
    found = _ROWS.search(text)
    if found is None:
        raise RuntimeError(f"{RETENTION} has no retention table between its two markers: put it back and use --finish")
    if not all(line.startswith("|") for line in found["rows"].splitlines()):
        raise RuntimeError(f"{RETENTION} has a text between the rows of the retention table and its closing marker: "
                           "move it out and use --finish")
    made = "".join(f"| {' | '.join(row)} |\n" for row in rows)
    return text[: found.start("rows")] + made + text[found.end("rows") :]


# ---- the version -------------------------------------------------------------------------------------------- #


def version_of(text: str) -> tuple[int, ...]:
    found = re.search(r'__version__ = "(\d+)\.(\d+)\.(\d+)"', text)
    if found is None:
        raise RuntimeError(f"{VERSION} has no version")
    return tuple(int(part) for part in found.groups())


def next_version(base: tuple[int, ...], ours: tuple[int, ...], theirs: tuple[int, ...]) -> tuple[int, ...]:
    """That of `main`, and one more when the branch had moved it: what it breaks is not in `main` yet."""
    if ours == base:
        return theirs
    return ours if theirs == base else (theirs[0], theirs[1] + 1, 0)


def settle_version(root: Path, base: str) -> str:
    texts = [at(root, commit, VERSION) for commit in (base, "HEAD", "MERGE_HEAD")]
    new = ".".join(str(part) for part in next_version(*(version_of(text) for text in texts)))
    settle(root, VERSION, re.sub(r'__version__ = "[\d.]+"', f'__version__ = "{new}"', texts[2]))
    return new


# ---- the migrations ----------------------------------------------------------------------------------------- #


def migrations(folder: Path) -> list[Migration]:
    found = []
    for path in sorted(folder.glob("*.py")):
        named = dict(_REVISION.findall(path.read_text(encoding="utf-8")))
        if "revision" in named:
            found.append(Migration(path.name, named["revision"], named.get("down_revision")))
    return found


def chained(own: list[Migration]) -> list[Migration]:
    """The branch's own, each behind its parent. They have to be one chain."""
    by_parent = {each.parent: each for each in own}
    revisions = {each.revision for each in own}
    first = [each for each in own if each.parent not in revisions]
    if len(first) != 1 or len(by_parent) != len(own):
        raise RuntimeError(f"the branch's migrations are not one chain: {', '.join(each.name for each in own)}")
    chain = first
    while (following := by_parent.get(chain[-1].revision)) is not None:
        chain.append(following)
    return chain


def sorted_after(name: str, stamp: str) -> tuple[str, str]:
    """The file name with a time after `stamp`, and that time. A name without one stays."""
    found = _STAMP.match(name)
    if found is None:
        return name, stamp
    if found[1] > stamp:
        return name, found[1]
    later = datetime.strptime(stamp, "%Y%m%d_%H%M") + timedelta(hours=1)
    return f"{later:%Y%m%d_%H%M}_{found[2]}", f"{later:%Y%m%d_%H%M}"


def follow(root: Path, name: str, parent: str, head: str) -> None:
    """Puts one migration behind another parent, in its code and in its text."""
    text = (root / VERSIONS / name).read_text(encoding="utf-8")
    text = re.sub(rf'^(down_revision\b[^=\n]*= *"){parent}"', rf'\g<1>{head}"', text, flags=re.MULTILINE)
    settle(root, f"{VERSIONS}/{name}", re.sub(rf"^(Revises: *){parent}", rf"\g<1>{head}", text, flags=re.MULTILINE))


def naming(root: Path, old: list[str]) -> list[str]:
    """The lines of the branch's files that still name an old parent or file."""
    found = []
    for path in git(root, "diff", "--name-only", "--diff-filter=d", "MERGE_HEAD").splitlines():
        if path in GENERATED or path.startswith(VERSIONS):
            continue
        lines = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        for number, line in enumerate(lines, start=1):
            found += [f"look at {path}:{number}, which names {each}" for each in old if each in line]
    return found


def settle_migrations(root: Path) -> list[str]:
    """Puts them behind the last one of `main`, and says what it moved, and what still names the old."""
    names = {Path(line).name for line in git(root, "ls-tree", "--name-only", "MERGE_HEAD", f"{VERSIONS}/").splitlines()}
    every = migrations(root / VERSIONS)
    theirs = [each for each in every if each.name in names]
    own = [each for each in every if each.name not in names]
    if not own or not theirs:
        return []
    heads = {each.revision for each in theirs} - {each.parent for each in theirs}
    if len(heads) != 1:
        raise RuntimeError(f"{MAIN} has {len(heads)} migrations without a successor")
    chain, head = chained(own), heads.pop()
    parent = chain[0].parent
    if parent is None or parent == head:
        return []
    said, old = [], [parent]
    stamp = max(found[1] for each in theirs if (found := _STAMP.match(each.name)))
    for each in chain:
        name, stamp = sorted_after(each.name, stamp)
        if name != each.name:
            git(root, "mv", f"{VERSIONS}/{each.name}", f"{VERSIONS}/{name}")
            old.append(Path(each.name).stem)
        if each is chain[0]:
            follow(root, name, parent, head)
        said.append(f"{name} ({each.revision}) follows {head if each is chain[0] else each.parent}")
    return said + naming(root, old)


# ---- the whole ---------------------------------------------------------------------------------------------- #


def generate(root: Path) -> None:
    """The retention table and the contracts from the code, and the clients from the contracts. Those of `main` are
    right when the branch has no code of its own that makes them."""
    if not git(root, "diff", "--name-only", "MERGE_HEAD", "--", "backend/src"):
        return
    settle(root, RETENTION, with_rows((root / RETENTION).read_text(encoding="utf-8"), declared_rows(root)))
    for contract, module, client, package in CONTRACTS:
        if not (root / "backend/src" / (module.replace(".", "/") + ".py")).exists():
            continue
        subprocess.run(["uv", "run", "--project", "backend", "python", "-m", module], cwd=root, check=True,
                       stdin=subprocess.DEVNULL)
        git(root, "add", "--", contract)
        if client is not None and package is not None:
            corepack = shutil.which("corepack") or "corepack"  # a .cmd on Windows
            subprocess.run([corepack, "pnpm", "run", "generate"], cwd=root / package, check=True,
                           stdout=subprocess.DEVNULL)
            git(root, "add", "--", client)


def begin(root: Path) -> str:
    """The merge, not committed; returns the commit where the two sides parted."""
    if git(root, "status", "--porcelain", "--untracked-files=no").strip():
        raise NotNow("the tree has changes: commit them first. After a join that you resolved, use --finish")
    if git(root, "branch", "--show-current").strip() in ("", "main"):
        raise NotNow("not on a branch of its own")
    git(root, "fetch", "-q", *MAIN.split("/"))
    base = git(root, "merge-base", "HEAD", MAIN).strip()
    if base == git(root, "rev-parse", MAIN).strip():
        raise NotNow(f"the branch has all of {MAIN}")
    git(root, "merge", "--no-commit", "--no-ff", MAIN, ok=(0, 1))
    return base


def join(root: Path, *, finish: bool = False) -> int:
    if finish:
        if not Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip()).exists():
            raise NotNow("no join is open here")
    else:
        base = begin(root)
        for path in unmerged(root):
            if path in GENERATED:
                git(root, "checkout", "--theirs", "--", path)
                git(root, "add", "--", path)
            elif (path == TIMES or CATALOGUE.fullmatch(path)) and settle_keys(root, path, base):
                print(f"settled {path}")
            elif path == RETENTION and settle_rows(root):
                print(f"settled {path}")
            elif BACKLOG.fullmatch(path) and settle_items(root, path, base):
                print(f"settled {path}")
        print(f"version {settle_version(root, base)}")
    for line in settle_migrations(root):
        print(line)
    if left := unmerged(root):
        print("\nYours to resolve, then `git add` them and run this with --finish:")
        print("\n".join(f"  {path}" for path in left))
        return 1
    try:
        generate(root)
    except (subprocess.CalledProcessError, OSError) as error:
        raise RuntimeError(
            f"{error}\nThe merge is there, but the retention table and the contracts were not made again. "
            "Install the packages (`uv sync --project backend --all-groups`, `corepack pnpm install`) and use --finish"
        ) from error
    print(f"\nJoined and staged. Read `git diff --cached {MAIN}`, run `tools/check.py --changed`, then commit.")
    return 0


def main(argv: list[str]) -> int:
    if set(argv) - {"--finish"}:
        print(__doc__)
        return 2
    root = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, text=True,
                               encoding="utf-8").stdout.strip())
    try:
        return join(root, finish="--finish" in argv)
    except (NotNow, RuntimeError) as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
