"""Shared fixtures for the backend tests."""

import hashlib
import os
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path

import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from horizon.core.model_weights import Weights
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
