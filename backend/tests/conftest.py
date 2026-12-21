"""Shared fixtures for the backend tests."""

import os
from collections.abc import Iterator
from functools import cache
from pathlib import Path

import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from horizon.core.settings import Settings
from horizon.core.telemetry import configure_telemetry

# Tests export no telemetry; they read spans in memory (`spans`). A process configures telemetry once, and
# importing horizon.entrypoints.api does it, so this is set before any test module is imported.
os.environ["HORIZON_OTLP_ENDPOINT"] = ""


@pytest.fixture(autouse=True)
def _clean_horizon_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts from the local defaults, whatever HORIZON_* the shell exports."""
    for name in list(os.environ):
        if name.upper().startswith("HORIZON_"):
            monkeypatch.delenv(name)


# What every deployed environment must set (infra/environments/<env>/api.values.yaml renders them).
DEPLOYED_LIMITS = {
    "HORIZON_LIMITS_SERIES_PER_RUN": "5000",
    "HORIZON_LIMITS_RUN_CONCURRENCY": "1",
    "HORIZON_LIMITS_TENANTS": "10",
    "HORIZON_LIMITS_UPLOAD_MB": "50",
}


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployed environment (staging) with its required limits and no connection settings."""
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "staging")
    for name, value in DEPLOYED_LIMITS.items():
        monkeypatch.setenv(name, value)


@cache
def _span_memory() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    telemetry = configure_telemetry(Settings(otlp_endpoint=None), role="api")  # the process-wide providers
    assert telemetry.log_handler is None, "telemetry was configured with an OTLP endpoint: tests must export nothing"
    telemetry.tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    """The spans this test finished, from the process-wide tracer provider."""
    exporter = _span_memory()
    exporter.clear()
    yield exporter
    exporter.clear()


@pytest.fixture(scope="session")
def local_lake() -> None:
    """The lake bucket and one user per runtime on the local stack's MinIO, as `make up` creates them. Idempotent."""
    import importlib.util

    from horizon.core.db_roles import ADMIN
    from horizon.core.settings import load_settings

    path = Path(__file__).resolve().parents[2] / "tools/lake_local.py"
    spec = importlib.util.spec_from_file_location("lake_local", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.MonkeyPatch.context() as monkeypatch:
        for name in list(os.environ):
            if name.upper().startswith("HORIZON_") and name != "HORIZON_OTLP_ENDPOINT":
                monkeypatch.delenv(name)
        module.bootstrap(load_settings(local_database_role=ADMIN))


@pytest.fixture(scope="session")
def local_keycloak() -> None:
    """The realm and the provisioner's local secret on the local stack's Keycloak, as `make up` sets them."""
    import importlib.util

    from horizon.core.settings import load_settings

    path = Path(__file__).resolve().parents[2] / "tools/keycloak_local.py"
    spec = importlib.util.spec_from_file_location("keycloak_local", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.MonkeyPatch.context() as monkeypatch:
        for name in list(os.environ):
            if name.upper().startswith("HORIZON_") and name != "HORIZON_OTLP_ENDPOINT":
                monkeypatch.delenv(name)
        module.bootstrap(load_settings())


@pytest.fixture(scope="session")
def database_roles() -> None:
    """The database roles on the local stack's `horizon` database, as `make up` creates them. Idempotent.

    Session-scoped, so it runs before `_clean_horizon_environment`: it clears HORIZON_* itself, so it bootstraps
    the same database the tests then connect to.
    """
    import asyncio

    from horizon.core.db_roles import ADMIN, bootstrap_database, local_passwords
    from horizon.core.settings import load_settings

    with pytest.MonkeyPatch.context() as monkeypatch:
        for name in list(os.environ):
            if name.upper().startswith("HORIZON_") and name != "HORIZON_OTLP_ENDPOINT":
                monkeypatch.delenv(name)
        asyncio.run(bootstrap_database(load_settings(local_database_role=ADMIN), local_passwords()))
