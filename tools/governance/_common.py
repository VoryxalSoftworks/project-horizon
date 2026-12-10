"""Shared helpers for the governance scripts (stdlib only)."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "workbot"))

import workbot  # noqa: E402

DEFAULT_REPO = "VoryxalSoftworks/forecasting-saas-project"


def client(repo: str | None = None) -> workbot.GitHub:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True).stdout.strip()
    return workbot.GitHub(token, repo or os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO))


class Report:
    """Collects what was applied and what GitHub refused, so gaps are explicit."""

    def __init__(self) -> None:
        self.applied: list[str] = []
        self.gaps: list[str] = []

    def ok(self, what: str) -> None:
        self.applied.append(what)
        print(f"  ok   {what}")

    def gap(self, what: str, error: Exception | str) -> None:
        self.gaps.append(f"{what}: {error}")
        print(f"  GAP  {what}: {error}")

    def summary(self) -> int:
        print(f"\n{len(self.applied)} applied, {len(self.gaps)} not enforceable on this plan / permissions:")
        for g in self.gaps:
            print(f"  - {g}")
        return 0
