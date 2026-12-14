"""The preview's workflow manifest (infra/environments/preview/workflow.yaml, #152) matches the code: every
variable it sets is a setting, the settings load from it alone, and each worker container polls a queue the
worker entrypoint knows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from horizon.core.settings import ENV_PREFIX, Settings, load_settings
from horizon.entrypoints.worker import LAZY_REGISTRY, REGISTRY

MANIFEST = Path(__file__).resolve().parents[2] / "infra/environments/preview/workflow.yaml"


def _documents() -> dict[str, Any]:
    with MANIFEST.open(encoding="utf-8") as file:
        return {document["kind"]: document for document in yaml.safe_load_all(file)}


def test_the_preview_settings_are_settings_and_load(monkeypatch: pytest.MonkeyPatch) -> None:
    variables: dict[str, str] = _documents()["ConfigMap"]["data"]
    for name, value in variables.items():
        assert name.startswith(ENV_PREFIX) and name.removeprefix(ENV_PREFIX).lower() in Settings.model_fields, name
        monkeypatch.setenv(name, value)

    settings = load_settings()

    assert (settings.environment, settings.pg_host, settings.temporal_address) == (
        "preview",
        "postgres",
        "temporal:7233",
    )
    assert settings.clickhouse_configured  # runs are published with their projections


def test_every_preview_worker_polls_a_known_queue() -> None:
    containers = _documents()["Deployment"]["spec"]["template"]["spec"]["containers"]
    queues = [container["args"][container["args"].index("--task-queue") + 1] for container in containers]

    assert set(queues) <= {*REGISTRY, *LAZY_REGISTRY}
    assert len(set(queues)) == len(queues)
