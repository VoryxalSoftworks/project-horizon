"""One Python everywhere, and scripts whose checks do not fail by chance (issue #419). Standard library and pytest only."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_pc_the_checks_and_the_images_have_the_same_python() -> None:
    """uv reads `backend/.python-version` for the environment it makes; one at the root would not count. Without it, it
    takes the newest Python of the PC, and code that 3.12 cannot run passes its tests there (#416)."""
    pinned = (ROOT / "backend/.python-version").read_text(encoding="utf-8").strip()
    written = {
        "backend/pyproject.toml": r'^requires-python = ">=([\d.]+)"',
        "infra/docker/*.Dockerfile": r"^FROM python:([\d.]+)-",
        ".github/workflows/*.yml": r'python-version: "([\d.]+)"',
    }
    for where, pattern in written.items():
        texts = [path.read_text(encoding="utf-8") for path in ROOT.glob(where)]
        found = {version for text in texts for version in re.findall(pattern, text, re.MULTILINE)}
        assert found == {pinned}, where


def test_no_script_searches_an_answer_that_is_still_coming() -> None:
    """`curl | grep -q` fails under pipefail when grep finds its text and leaves before curl has written everything."""
    for script in (ROOT / "infra/scripts").glob("*.sh"):
        lines = script.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
        assert [line for line in lines if re.search(r"^[^#]*curl .*\|\s*grep -\w*q", line)] == [], script.name
