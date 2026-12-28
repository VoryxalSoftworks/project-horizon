"""The backend's version is written once, so that two pull requests seldom conflict on it (issue #560). Standard library
and pytest only, as the CI `workbot` job runs these tests without the backend."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = "backend/src/horizon/__init__.py"


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_the_version_is_written_once() -> None:
    [version] = re.findall(r'^__version__ = "(\d+\.\d+\.\d+)"$', read(SOURCE), re.M)
    project = tomllib.loads(read("backend/pyproject.toml"))
    assert "version" not in project["project"] and project["project"]["dynamic"] == ["version"]
    assert f"backend/{project['tool']['hatch']['version']['path']}" == SOURCE
    [locked] = [package for package in tomllib.loads(read("backend/uv.lock"))["package"] if package["name"] == "horizon"]
    assert "version" not in locked, "write the lock file again: `uv lock --project backend`"
    # Generated from it: `backend` fails when the file is not up to date.
    assert re.search(rf"^  version: {re.escape(version)}$", read("api/openapi.yaml"), re.M), (
        "write the contract again: `uv run --project backend python -m horizon.entrypoints.openapi`")
