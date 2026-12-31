"""Links that sync_roadmap writes into GitHub issues name the repository (issue #243).

Standard library and pytest only, so the CI `workbot` job runs them without installing the backend.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "governance"))

import sync_roadmap  # noqa: E402
from _common import DEFAULT_REPO  # noqa: E402

REPO = "VoryxalSoftworks/project-horizon"


def test_links_name_the_repository() -> None:
    phase = {"key": "phase-0", "title": "Phase 0", "owner": "owner", "owner_team": "team", "goal": "Goal."}
    milestone = {
        "key": "m0-local",
        "title": "M0.1 Local foundation",
        "due": "2027-01-01",
        "owner": "owner",
        "owner_team": "team",
        "goal": "Goal.",
        "exit": [],
    }
    body = sync_roadmap.tracking_body(phase, [milestone], [], {}, {"m0-local": 5})

    assert DEFAULT_REPO == REPO
    assert sync_roadmap.BLOB == f"https://github.com/{REPO}/blob/main"
    assert f"[M0.1 Local foundation](https://github.com/{REPO}/milestone/5)" in body
    assert f"(https://github.com/{REPO}/blob/main/.github/roadmap)" in body


def test_the_roadmap_is_valid() -> None:
    """An invalid one stops the roadmap report on every merge, so a pull request must not bring it in (issue #356)."""
    sync_roadmap.validate(*sync_roadmap.load())


def test_items_in_files_of_their_own_follow_their_prerequisites(tmp_path: Path) -> None:
    def item(key: str, *prereqs: str) -> str:
        return f'key = "{key}"\nmilestone = "m"\nprereqs = {list(prereqs)}\n'.replace("'", '"')

    (tmp_path / "backlog/items").mkdir(parents=True)
    (tmp_path / "roadmap.toml").write_text('[[phase]]\nkey = "p"\n[[milestone]]\nkey = "m"\nphase = "p"\nexit = []\n')
    (tmp_path / "backlog/phase-0.toml").write_text("[[issue]]\n" + item("old", "a-new"))
    (tmp_path / "backlog/items/a-new.toml").write_text(item("a-new", "z-new"))
    (tmp_path / "backlog/items/z-new.toml").write_text(item("z-new"))

    phases, milestones, items = sync_roadmap.load(tmp_path)
    assert [each["key"] for each in items] == ["z-new", "a-new", "old"]
    sync_roadmap.validate(phases, milestones, items)

    (tmp_path / "backlog/items/z-new.toml").write_text(item("z-new", "a-new"))
    with pytest.raises(SystemExit, match="not defined earlier"):  # they wait for each other
        sync_roadmap.validate(*sync_roadmap.load(tmp_path))
    (tmp_path / "backlog/items/other.toml").write_text(item("z-new"))
    with pytest.raises(SystemExit, match="named after the key"):
        sync_roadmap.load(tmp_path)
