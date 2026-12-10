"""Shared fixtures for the backend tests."""

import os

import pytest


@pytest.fixture(autouse=True)
def _clean_horizon_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts from the local defaults, whatever HORIZON_* the shell exports."""
    for name in list(os.environ):
        if name.upper().startswith("HORIZON_"):
            monkeypatch.delenv(name)
