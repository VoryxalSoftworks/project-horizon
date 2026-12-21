"""Fixtures of the ingestion gateway's tests."""

from __future__ import annotations

import pytest
from agent_certs import TestCA


@pytest.fixture(scope="session")
def agent_ca() -> TestCA:
    return TestCA.new()
