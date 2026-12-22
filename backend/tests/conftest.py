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


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--part", metavar="I/N", help="run only every Nth test file, from the Ith (CI splits the suite)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep the files of `--part I/N`. Whole files, so module fixtures run once; in turn, so slow neighbours part."""
    option: str | None = config.getoption("--part")
    if option is None:
        return
    part, parts = (int(number) for number in option.split("/"))
    if not 1 <= part <= parts:
        raise pytest.UsageError("--part is I/N, with I from 1 to N")
    kept = set(sorted({item.path for item in items})[part - 1 :: parts])
    config.hook.pytest_deselected(items=[item for item in items if item.path not in kept])
    items[:] = [item for item in items if item.path in kept]


@pytest.fixture(autouse=True)
def _clean_horizon_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts from the local defaults, whatever HORIZON_* the shell exports."""
    for name in list(os.environ):
        if name.upper().startswith("HORIZON_"):
            monkeypatch.delenv(name)


@pytest.fixture(scope="session")
def temporal_namespace() -> Iterator[str]:
    """A namespace of this run's own on the local stack's Temporal dev server, deleted when the run ends.

    Every module's task queue has a fixed name, so two runs against one stack (two worktrees, two sessions)
    sharing `default` would each take the other's workflows and fail them against its own throwaway database.
    """
    import asyncio
    import uuid

    from google.protobuf.duration_pb2 import Duration
    from temporalio.api.enums.v1 import IndexedValueType
    from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest, DeleteNamespaceRequest
    from temporalio.api.workflowservice.v1 import RegisterNamespaceRequest
    from temporalio.client import Client

    from horizon.core.settings import load_settings
    from horizon.core.workflows.conventions import TENANT_ID

    address = load_settings().temporal_address
    assert address is not None
    name = f"horizon-test-{uuid.uuid4().hex[:12]}"

    async def create() -> None:
        client = await Client.connect(address)
        await client.workflow_service.register_namespace(
            RegisterNamespaceRequest(namespace=name, workflow_execution_retention_period=Duration(seconds=86_400))
        )
        # Search attributes belong to a namespace: compose.yaml registers TenantId on `default` only.
        await client.operator_service.add_search_attributes(
            AddSearchAttributesRequest(
                namespace=name, search_attributes={TENANT_ID.name: IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD}
            )
        )
        own = await Client.connect(address, namespace=name)
        for _ in range(100):  # a new namespace reaches the server's caches within seconds
            try:
                await own.count_workflows()
                return
            except Exception:  # noqa: BLE001 - not served yet; the last attempt raises
                await asyncio.sleep(0.1)
        await own.count_workflows()

    async def delete() -> None:
        client = await Client.connect(address)
        await client.operator_service.delete_namespace(DeleteNamespaceRequest(namespace=name))

    asyncio.run(create())
    try:
        yield name
    finally:
        asyncio.run(delete())


@pytest.fixture(autouse=True)
def _own_temporal_namespace(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _clean_horizon_environment: None
) -> None:
    """Integration tests reach Temporal in this run's own namespace (`temporal_namespace`)."""
    if request.node.get_closest_marker("integration") is not None:
        monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", request.getfixturevalue("temporal_namespace"))


# What every deployed environment must set (`api.limits` in infra/environments/<env>/api.values.yaml).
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
