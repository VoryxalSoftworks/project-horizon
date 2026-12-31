"""Shared fixtures for the backend tests."""

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import pytest
from filelock import FileLock
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from horizon.core.model_weights import Weights
from horizon.core.settings import Settings
from horizon.core.telemetry import configure_telemetry

# Tests export no telemetry; they read spans in memory (`spans`). A process configures telemetry once, and
# importing horizon.entrypoints.api does it, so this is set before any test module is imported.
os.environ["HORIZON_OTLP_ENDPOINT"] = ""

# Tests in several processes (`pytest -n`) already use every processor. LightGBM's four threads in each of them would
# spin waiting for one another, and a test of seconds would take minutes. OpenMP reads this when it loads, so it is set
# before any test module is imported; the number of threads changes no forecast these tests check.
if "PYTEST_XDIST_WORKER" in os.environ:
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")


TIMES = Path(__file__).with_name("integration_times.json")  # seconds of the slow files, from tools/integration_times.py
SHORT = 10.0  # seconds, about, of a file that is not there
OWN = re.compile(r"^# ci: about (\d+) s$", re.MULTILINE)  # what a new slow file says of itself, until the table has it
OLD = (60.0, 1.5)  # a file is slower than the table knows by over so many seconds, and by over so many times


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--part", metavar="I/N", help="run only one of N shares of the test files (CI splits the suite)")


def known_times(files: Iterable[Path]) -> dict[str, float]:
    """The table, and for a file that is not there what it says of itself. A line in a new file never conflicts."""
    times = {}
    for file in files:
        if file.is_file() and (found := OWN.search(file.read_text(encoding="utf-8"))):
            times[file.name] = float(found[1])
    return times | json.loads(TIMES.read_text(encoding="utf-8"))


def share_files(files: Iterable[Path], parts: int, times: Mapping[str, float]) -> list[list[Path]]:
    """The files in `parts` shares that take about the same time, each with its slowest files first: every file, the
    slowest first, goes to the share with the least so far. The same for the same files and times, so that jobs that
    know nothing of each other agree. Old times make the shares uneven and leave no file out."""
    seconds = {file: times.get(file.name, SHORT) for file in files}
    shares: list[list[Path]] = [[] for _ in range(parts)]
    filled = [0.0] * parts
    for file in sorted(seconds, key=lambda file: (-seconds[file], file)):
        least = filled.index(min(filled))
        shares[least].append(file)
        filled[least] += seconds[file]
    return shares


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep the files of `--part I/N`, the slowest first. Whole files, so module fixtures run once."""
    option: str | None = config.getoption("--part")
    if option is None:
        return
    part, parts = (int(number) for number in option.split("/"))
    if not 1 <= part <= parts:
        raise pytest.UsageError("--part is I/N, with I from 1 to N")
    files = {item.path for item in items}
    place = {file: at for at, file in enumerate(share_files(files, parts, known_times(files))[part - 1])}
    config.hook.pytest_deselected(items=[item for item in items if item.path not in place])
    items[:] = sorted((item for item in items if item.path in place), key=lambda item: place[item.path])


def slower_than_known(taken: Mapping[str, float], times: Mapping[str, float]) -> dict[str, tuple[float, float]]:
    """The files that make the shares uneven: what each took, and what the table says."""
    known = {name: times.get(name, SHORT) for name in taken}
    return {
        name: (taken[name], known[name])
        for name in sorted(taken, key=lambda name: known[name] - taken[name])
        if taken[name] > known[name] + OLD[0] and taken[name] > known[name] * OLD[1]
    }


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    """In `ci`, say when the table of times is out of date: the parts get uneven, and nothing else shows it."""
    if not config.getoption("--part") or "GITHUB_ACTIONS" not in os.environ:
        return
    taken: dict[str, float] = {}
    paths: set[Path] = set()
    for reports in terminalreporter.stats.values():
        for report in reports:
            if isinstance(report, pytest.TestReport):
                path = config.rootpath / report.nodeid.split("::")[0]
                name = path.name
                paths.add(path)
                taken[name] = taken.get(name, 0.0) + report.duration
    for name, (seconds, known) in slower_than_known(taken, known_times(paths)).items():
        terminalreporter.write_line(
            f"::warning title=integration_times.json is out of date::{name} took {seconds:.0f} s and the table says "
            f"{known:.0f}. Write it again: uv run --project backend tools/integration_times.py <run ids>"
        )


# Another Keycloak than the local stack's, to test a realm file that the local realm does not have yet.
TEST_KEYCLOAK = os.environ.get("HORIZON_TEST_KEYCLOAK")


@pytest.fixture(autouse=True)
def _clean_horizon_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts from the local defaults, whatever HORIZON_* the shell exports."""
    for name in list(os.environ):
        if name.upper().startswith("HORIZON_"):
            monkeypatch.delenv(name)


@contextmanager
def _temporal_namespace() -> Iterator[str]:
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


@pytest.fixture(scope="session")
def temporal_namespace() -> Iterator[str]:
    """A namespace of this run's own on the local stack's Temporal dev server, deleted when the run ends.

    Every module's task queue has a fixed name, so two runs against one stack (two worktrees, two sessions)
    sharing `default` would each take the other's workflows and fail them against its own throwaway database.
    """
    with _temporal_namespace() as name:
        yield name


@pytest.fixture(scope="module")
def file_temporal_namespace() -> Iterator[str]:
    """A namespace for one file whose tests start workflows and run no worker: the next file's never see them."""
    with _temporal_namespace() as name:
        yield name


@pytest.fixture(autouse=True)
def _own_temporal_namespace(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _clean_horizon_environment: None
) -> None:
    """Integration tests reach Temporal in this run's own namespace (`temporal_namespace`), and the Keycloak of
    `HORIZON_TEST_KEYCLOAK` when it is set."""
    if request.node.get_closest_marker("integration") is not None:
        monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", request.getfixturevalue("temporal_namespace"))
        # A request gives Temporal 2 seconds, and four processes of tests can keep its dev server busy for longer.
        monkeypatch.setattr("horizon.modules.planning.workflows.grid_load_starter.START_SECONDS", 30)
        if TEST_KEYCLOAK is not None:
            monkeypatch.setenv("HORIZON_OIDC_ISSUER", f"{TEST_KEYCLOAK}/realms/horizon")
            monkeypatch.setenv("HORIZON_SUPPLIER_OIDC_ISSUER", f"{TEST_KEYCLOAK}/realms/horizon-suppliers")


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


@contextmanager
def _first_to_set_up(tmp_path_factory: pytest.TempPathFactory, what: str) -> Iterator[bool]:
    """Whether this process sets up ``what``, a service every process of the run shares (`pytest -n`): the first one
    does, while the others wait, and none repeats it under another's running tests."""
    root = tmp_path_factory.getbasetemp().parent
    run = os.environ.get("PYTEST_XDIST_TESTRUNUID")  # unset in a run of one process
    done = root / f"{what}-{run}.done"
    with FileLock(root / f"{what}.lock"):
        yield run is None or not done.exists()
        if run is not None:
            done.touch()


@pytest.fixture(scope="session")
def local_lake(tmp_path_factory: pytest.TempPathFactory) -> None:
    """The lake bucket and one user per runtime on the local stack's MinIO, as `make up` creates them. Idempotent."""
    import importlib.util

    from horizon.core.db_roles import ADMIN
    from horizon.core.settings import load_settings

    path = Path(__file__).resolve().parents[2] / "tools/lake_local.py"
    spec = importlib.util.spec_from_file_location("lake_local", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with _first_to_set_up(tmp_path_factory, "lake") as first, pytest.MonkeyPatch.context() as monkeypatch:
        if not first:
            return
        for name in list(os.environ):
            if name.upper().startswith("HORIZON_") and name != "HORIZON_OTLP_ENDPOINT":
                monkeypatch.delenv(name)
        module.bootstrap(load_settings(local_database_role=ADMIN))


@pytest.fixture(scope="session")
def local_keycloak(tmp_path_factory: pytest.TempPathFactory) -> None:
    """The realm and the provisioner's local secret on the local stack's Keycloak, as `make up` sets them."""
    import importlib.util

    from horizon.core.settings import load_settings

    path = Path(__file__).resolve().parents[2] / "tools/keycloak_local.py"
    spec = importlib.util.spec_from_file_location("keycloak_local", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with _first_to_set_up(tmp_path_factory, "keycloak") as first, pytest.MonkeyPatch.context() as monkeypatch:
        if not first:
            return
        for name in list(os.environ):
            if name.upper().startswith("HORIZON_") and name != "HORIZON_OTLP_ENDPOINT":
                monkeypatch.delenv(name)
        if TEST_KEYCLOAK is not None:
            monkeypatch.setenv("HORIZON_OIDC_ISSUER", f"{TEST_KEYCLOAK}/realms/horizon")
            monkeypatch.setenv("HORIZON_SUPPLIER_OIDC_ISSUER", f"{TEST_KEYCLOAK}/realms/horizon-suppliers")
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


SMALL_CHRONOS = {
    "context_length": 2048,
    "input_patch_size": 16,
    "input_patch_stride": 16,
    "prediction_length": 64,
    "quantiles": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9],
    "use_reg_token": True,
}


def _small_chronos(directory: Path, seed: int = 0) -> Weights:
    """A Chronos-Bolt of one layer with random weights, saved as safetensors, and its pinned weights: a model that
    runs like the real one without a download. Needs the `foundation` group."""
    import torch  # noqa: PLC0415 - the foundation group: only the tests that build a model import it
    from chronos.chronos_bolt import ChronosBoltModelForForecasting  # noqa: PLC0415
    from transformers import T5Config  # noqa: PLC0415

    config = T5Config(
        architectures=["ChronosBoltModelForForecasting"],
        chronos_config=SMALL_CHRONOS,
        chronos_pipeline_class="ChronosBoltPipeline",
        d_model=16,
        d_ff=32,
        d_kv=8,
        num_heads=2,
        num_layers=1,
        num_decoder_layers=1,
        vocab_size=2,
        pad_token_id=0,
        eos_token_id=1,
        decoder_start_token_id=0,
        reg_token_id=1,
        is_encoder_decoder=True,
        feed_forward_proj="relu",
    )
    torch.manual_seed(seed)
    ChronosBoltModelForForecasting(config).save_pretrained(directory, safe_serialization=True)
    files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.iterdir() if p.is_file()}
    return Weights("chronos_bolt_test", "test", "0" * 40, files)


@pytest.fixture(scope="session")
def small_chronos() -> Callable[[Path], Weights]:
    """Builds a small Chronos-Bolt in a directory (`_small_chronos`)."""
    return _small_chronos
