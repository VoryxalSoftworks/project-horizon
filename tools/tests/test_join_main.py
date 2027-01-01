"""`tools/join_main.py`: it settles what both sides only added, keeps every other conflict and commits
nothing (issue #630)."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import join_main  # noqa: E402

TEXTS = "apps/web/src/i18n/en.json"
BACKLOG = ".github/roadmap/backlog/phase-0.toml"
DECLARATION = "backend/src/horizon/core/retention.py"
HEAD = "# Data\n\nAbove.\n\n<!-- retention -->\n| Where | Kept |\n|---|---|\n"


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, encoding="utf-8").stdout


def migration(revision: str, parent: str | None) -> str:
    down = f'"{parent}"' if parent else "None"
    return (f'"""A table.\n\nRevision ID: {revision}\nRevises: {parent or ""}\n"""\n\nrevision: str = "{revision}"\n'
            f"down_revision: str | None = {down}\n")


def keys(**values: object) -> str:
    return json.dumps(values, indent=2) + "\n"


def item(key: str) -> str:
    return f'[[issue]]\nkey = "{key}"\nprereqs = []\n'


def declaration(*lines: str) -> str:
    """Stands for the module: a line for each way to keep, with lines between them that git needs to join two edits."""
    return "\n\n\n\n".join(lines) + "\n"


def document(*rows: str, above: str = "Above.", below: str = "Below.") -> str:
    table = "".join(f"| {row} |\n" for row in rows)
    return HEAD.replace("Above.", above) + table + f"<!-- /retention -->\n\n## Next\n\nMore.\n\n{below}\n"


def rows_of(root: Path) -> list[list[str]]:
    """What `documented()` gives: one row for all that is kept alike."""
    alike: dict[str, list[str]] = {}
    for line in (root / DECLARATION).read_text(encoding="utf-8").split("\n"):
        if line:
            name, kept = line.split(": ")
            alike.setdefault(kept, []).append(f"`{name}`")
    return [[", ".join(names), kept] for kept, names in alike.items()]


class Repo:
    def __init__(self, folder: Path) -> None:
        self.origin, self.root = folder / "origin", folder / "clone"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        self.name(self.origin)
        self.commit(self.origin, {
            join_main.VERSION: '"""Horizon backend."""\n\n__version__ = "0.4.0"\n',
            join_main.TIMES: keys(a=3, b=1),
            TEXTS: keys(hello="Hello", bye="Bye"),
            f"{join_main.VERSIONS}/20260101_0900_first.py": migration("aaa1", None),
            "notes.md": "one\n",
            BACKLOG: item("first"),
            DECLARATION: declaration("a: always", "m: a year"),
            join_main.RETENTION: document("`a` | always", "`m` | a year"),
        })
        git(folder, "clone", "-q", "-c", "core.autocrlf=false", str(self.origin), str(self.root))
        self.name(self.root)
        git(self.root, "switch", "-q", "-c", "feat/1-x")

    @staticmethod
    def name(root: Path) -> None:
        git(root, "config", "user.name", "t"), git(root, "config", "user.email", "t@example.com")
        git(root, "config", "core.autocrlf", "false")

    @staticmethod
    def commit(root: Path, files: Mapping[str, str]) -> None:
        for path, text in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text, encoding="utf-8", newline="\n")
        git(root, "add", "."), git(root, "commit", "-qm", "change")

    def ours(self, files: Mapping[str, str]) -> None:
        self.commit(self.root, files)

    def theirs(self, files: Mapping[str, str]) -> None:
        self.commit(self.origin, files)

    def read(self, path: str) -> str:
        return (self.root / path).read_text(encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    monkeypatch.setattr(join_main, "declared_rows", rows_of)  # needs the backend. No module here writes a contract
    return Repo(tmp_path)


def version(number: str) -> str:
    return f'"""Horizon backend."""\n\n__version__ = "{number}"\n'


def test_what_both_sides_added_is_settled_without_a_commit(repo: Repo) -> None:
    repo.ours({join_main.VERSION: version("0.5.0"), join_main.TIMES: keys(a=3, mine=9, b=1),
               TEXTS: keys(hello="Hello", mine="Mine", bye="Bye")})
    repo.theirs({join_main.VERSION: version("0.6.0"), join_main.TIMES: keys(a=3, other=2, b=1),
                 TEXTS: keys(hello="Hello", other="Other", bye="Goodbye")})
    before = git(repo.root, "rev-parse", "HEAD")

    assert join_main.join(repo.root) == 0

    assert repo.read(join_main.VERSION) == version("0.7.0")
    assert json.loads(repo.read(join_main.TIMES)) == {"a": 3, "mine": 9, "other": 2, "b": 1}
    assert list(json.loads(repo.read(TEXTS)).items()) == [
        ("hello", "Hello"), ("mine", "Mine"), ("other", "Other"), ("bye", "Goodbye")]
    assert git(repo.root, "rev-parse", "HEAD") == before and not join_main.unmerged(repo.root)
    git(repo.root, "commit", "-qm", "join")
    assert git(repo.root, "rev-list", "--count", "HEAD..origin/main").strip() == "0"


@pytest.mark.parametrize(
    ("ours", "theirs", "joined"),
    [
        ("0.4.0", "0.6.0", "0.6.0"),  # the branch breaks nothing
        ("0.5.0", "0.4.0", "0.5.0"),  # main did not move
        ("0.5.0", "0.5.0", "0.6.0"),  # both took the same number, which git sees as no conflict
    ],
)
def test_the_version_is_that_of_main_and_one_more_if_the_branch_moved_it(repo: Repo, ours: str, theirs: str, joined: str
                                                                         ) -> None:
    repo.ours({join_main.VERSION: version(ours), "ours.md": "x\n"})
    repo.theirs({join_main.VERSION: version(theirs), "theirs.md": "x\n"})

    assert join_main.join(repo.root) == 0
    assert repo.read(join_main.VERSION) == version(joined)


def test_a_text_that_both_changed_stays_in_conflict(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.ours({TEXTS: keys(hello="Hi", bye="Bye"), "notes.md": "mine\n"})
    repo.theirs({TEXTS: keys(hello="Good day", bye="Bye"), "notes.md": "other\n"})

    assert join_main.join(repo.root) == 1
    assert join_main.unmerged(repo.root) == [TEXTS, "notes.md"]
    assert "<<<<<<<" in repo.read(TEXTS) and "--finish" in capsys.readouterr().out

    for path, text in {TEXTS: keys(hello="Hi", bye="Bye"), "notes.md": "both\n"}.items():
        join_main.settle(repo.root, path, text)
    assert join_main.join(repo.root, finish=True) == 0


def test_items_added_to_the_backlog_by_both_are_all_there(repo: Repo) -> None:
    repo.ours({BACKLOG: item("first") + "\n# mine\n" + item("mine")})
    repo.theirs({BACKLOG: item("first") + "\n# other\n" + item("other")})

    assert join_main.join(repo.root) == 0
    assert [each["key"] for each in tomllib.loads(repo.read(BACKLOG))["issue"]] == ["first", "other", "mine"]


MINE = (declaration("mine: always", "a: always", "m: a year"), "`mine`, `a` | always")
OTHER = (declaration("a: always", "m: a year", "other: always"), "`a`, `other` | always")
BOTH = ("`mine`, `a`, `other` | always", "`m` | a year")


@pytest.mark.parametrize("style", ["merge", "diff3", "zdiff3"])
def test_the_retention_table_is_made_again_from_the_declaration(repo: Repo, style: str) -> None:
    git(repo.root, "config", "merge.conflictstyle", style)
    repo.ours({DECLARATION: MINE[0], join_main.RETENTION: document(MINE[1], "`m` | a year", above="Ours.")})
    repo.theirs({DECLARATION: OTHER[0], join_main.RETENTION: document(OTHER[1], "`m` | a year", below="Theirs.")})

    assert join_main.join(repo.root) == 0
    assert repo.read(join_main.RETENTION) == document(*BOTH, above="Ours.", below="Theirs.")
    assert git(repo.root, "diff", "--name-only") == ""  # all of it is staged


def test_a_conflict_elsewhere_in_the_document_stays(repo: Repo, capsys: pytest.CaptureFixture[str]) -> None:
    repo.ours({DECLARATION: MINE[0], join_main.RETENTION: document(MINE[1], "`m` | a year", below="Ours.")})
    repo.theirs({DECLARATION: OTHER[0], join_main.RETENTION: document(OTHER[1], "`m` | a year", below="Theirs.")})

    assert join_main.join(repo.root) == 1
    assert join_main.unmerged(repo.root) == [join_main.RETENTION]
    assert f"  {join_main.RETENTION}" in capsys.readouterr().out
    left = repo.read(join_main.RETENTION)
    assert left.count("<<<<<<<") == 1 and "Ours.\n" in left and "Theirs.\n" in left
    assert left.index("<<<<<<<") > left.index("<!-- /retention -->")

    resolved = document(OTHER[1], "`m` | a year", below="Ours and theirs.")
    join_main.settle(repo.root, join_main.RETENTION, resolved)
    assert join_main.join(repo.root, finish=True) == 0
    assert repo.read(join_main.RETENTION) == document(*BOTH, below="Ours and theirs.")


def test_a_conflict_in_the_declaration_stays_and_the_table_waits_for_it(repo: Repo) -> None:
    repo.ours({DECLARATION: declaration("a: always", "mine: always", "m: a year"),
               join_main.RETENTION: document("`a`, `mine` | always", "`m` | a year")})
    repo.theirs({DECLARATION: declaration("a: always", "other: always", "m: a year"),
                 join_main.RETENTION: document("`a`, `other` | always", "`m` | a year")})

    assert join_main.join(repo.root) == 1
    assert join_main.unmerged(repo.root) == [DECLARATION] and "<<<<<<<" in repo.read(DECLARATION)

    join_main.settle(repo.root, DECLARATION, declaration("a: always", "mine: always", "other: always", "m: a year"))
    assert join_main.join(repo.root, finish=True) == 0
    assert repo.read(join_main.RETENTION) == document("`a`, `mine`, `other` | always", "`m` | a year")


@pytest.mark.parametrize(
    ("conflict", "rows"),
    [
        ("<<<<<<< HEAD\n| a |\n=======\n| b |\n<!-- /retention -->\nText.\n>>>>>>> main\n", ""),  # it goes past the end
        ("<<<<<<< HEAD\n| a |\nA note.\n=======\n| b |\n>>>>>>> main\n", ""),  # text of a person in the table
        ("", "| a |\n"),
    ],
)
def test_what_is_not_only_rows_is_left_to_a_person(conflict: str, rows: str) -> None:
    assert join_main.with_rows_of_main(f"{HEAD}{rows}{conflict}<!-- /retention -->\n") is None


def test_a_note_inside_the_table_is_not_lost() -> None:
    text = f"{HEAD}| a | b |\n\nA note.\n<!-- /retention -->\n"
    with pytest.raises(RuntimeError, match="move it out"):
        join_main.with_rows(text, [["c", "d"]])


def test_an_item_that_both_changed_stays_in_conflict(repo: Repo) -> None:
    repo.ours({BACKLOG: item("mine")})
    repo.theirs({BACKLOG: item("other")})

    assert join_main.join(repo.root) == 1
    assert join_main.unmerged(repo.root) == [BACKLOG]


@pytest.mark.parametrize(
    ("base", "ours", "theirs", "merged"),
    [
        ({"a": 1}, {}, {"a": 1, "b": 2}, {"b": 2}),  # we took it out
        ({"a": 1}, {"a": 1, "b": 2}, {}, {"b": 2}),  # main took it out
        ({"a": 1}, {}, {"a": 2}, None),  # taken out here, changed there
        ({}, {"a": 1}, {"a": 1}, {"a": 1}),
        ({}, {"a": 1}, {"a": 2}, None),
    ],
)
def test_keys_of_three_sides(base: dict[str, object], ours: dict[str, object], theirs: dict[str, object],
                             merged: dict[str, object] | None) -> None:
    assert join_main.merged_keys(base, ours, theirs) == merged


def test_new_migrations_follow_the_last_one_of_main_in_their_order(repo: Repo, capsys: pytest.CaptureFixture[str]
                                                                   ) -> None:
    folder = join_main.VERSIONS
    repo.ours({f"{folder}/20260102_0900_mine.py": migration("bbb1", "aaa1"),
               f"{folder}/20260102_1000_mine_too.py": migration("bbb2", "bbb1"),
               "tests.py": 'downgrade("aaa1")\n'})
    repo.theirs({f"{folder}/20260103_0900_other.py": migration("ccc1", "aaa1")})

    assert join_main.join(repo.root) == 0

    chain = {each.revision: (each.name, each.parent) for each in join_main.migrations(repo.root / folder)}
    assert chain == {"aaa1": ("20260101_0900_first.py", None), "ccc1": ("20260103_0900_other.py", "aaa1"),
                     "bbb1": ("20260103_1000_mine.py", "ccc1"), "bbb2": ("20260103_1100_mine_too.py", "bbb1")}
    assert "Revises: ccc1" in repo.read(f"{folder}/20260103_1000_mine.py")
    assert "look at tests.py:1, which names aaa1" in capsys.readouterr().out
    assert join_main.settle_migrations(repo.root) == []  # a second time changes nothing


def test_migrations_that_are_no_chain_are_left_for_a_person(repo: Repo) -> None:
    folder = join_main.VERSIONS
    repo.ours({f"{folder}/20260102_0900_b.py": migration("bbb1", "aaa1"),
               f"{folder}/20260102_1000_c.py": migration("bbb2", "aaa1")})
    repo.theirs({f"{folder}/20260103_0900_other.py": migration("ccc1", "aaa1")})

    with pytest.raises(RuntimeError, match="not one chain"):
        join_main.join(repo.root)


def test_nothing_is_changed_when_it_cannot_begin(repo: Repo) -> None:
    with pytest.raises(join_main.NotNow, match="has all of"):
        join_main.join(repo.root)
    repo.theirs({"notes.md": "other\n"})
    (repo.root / "notes.md").write_text("not committed\n", encoding="utf-8")
    with pytest.raises(join_main.NotNow, match="has changes"):
        join_main.join(repo.root)
    assert repo.read("notes.md") == "not committed\n"
    with pytest.raises(join_main.NotNow, match="no join is open"):
        join_main.join(repo.root, finish=True)
    git(repo.root, "checkout", "-q", "notes.md"), git(repo.root, "switch", "-q", "main")
    with pytest.raises(join_main.NotNow, match="branch of its own"):
        join_main.join(repo.root)


def test_the_files_it_knows_are_there() -> None:
    root = Path(__file__).resolve().parents[2]
    for path in (join_main.VERSION, join_main.VERSIONS, join_main.TIMES):
        assert (root / path).exists(), path
    text = (root / join_main.RETENTION).read_text(encoding="utf-8")
    listed = text.split("<!-- retention -->\n")[1].split("<!-- /retention -->")[0].splitlines()[2:]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in listed]
    assert len(rows) > 10 and join_main.with_rows(text, rows) == text, "written as it is today"
    for contract, module, client, package in join_main.CONTRACTS[:2]:
        assert (root / contract).exists() and (root / "backend/src" / (module.replace(".", "/") + ".py")).exists()
        assert client is not None and package is not None and (root / client).exists()
        assert '"generate"' in (root / package / "package.json").read_text(encoding="utf-8")
    assert [path for path in root.glob("apps/*/src/i18n/*.json")
            if not join_main.CATALOGUE.fullmatch(path.relative_to(root).as_posix())] == []
