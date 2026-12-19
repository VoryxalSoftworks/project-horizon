"""The preview's workflow manifest (infra/environments/preview/workflow.yaml, #152) matches the code: every
variable it sets is a setting, and the settings load from it alone. In every environment, each worker container
of the chart (infra/environments/<env>/worker.values.yaml) polls a queue the worker entrypoint knows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from horizon.core.settings import ENV_PREFIX, Settings, load_settings
from horizon.entrypoints.worker import LAZY_REGISTRY, REGISTRY

ENVIRONMENTS = Path(__file__).resolve().parents[2] / "infra/environments"
MANIFEST = ENVIRONMENTS / "preview/workflow.yaml"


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


@pytest.mark.parametrize("env", ["preview", "sandbox", "dev", "staging", "production"])
def test_every_worker_polls_a_known_queue(env: str) -> None:
    values = yaml.safe_load((ENVIRONMENTS / env / "worker.values.yaml").read_text(encoding="utf-8"))
    queues = [queue["name"] for queue in values["worker"]["queues"]]

    assert queues and set(queues) <= {*REGISTRY, *LAZY_REGISTRY}
    assert len(set(queues)) == len(queues)
