"""The preview's workflow manifest (infra/environments/preview/workflow.yaml, #152) matches the code: every
variable it sets is a setting, and the settings load from it alone. In every environment, each queue of the
worker entrypoint has one worker: in the shared pod (infra/environments/<env>/worker.values.yaml) or of its own."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from horizon.core.settings import ENV_PREFIX, Settings, load_settings
from horizon.entrypoints.worker import LAZY_REGISTRY, PROJECTION_QUEUE, REGISTRY

ENVIRONMENTS = Path(__file__).resolve().parents[2] / "infra/environments"
CHART = ENVIRONMENTS.parent / "helm/horizon/charts/worker/values.yaml"
MANIFEST = ENVIRONMENTS / "preview/workflow.yaml"


def _documents() -> dict[str, Any]:
    with MANIFEST.open(encoding="utf-8") as file:
        return {document["metadata"]["name"]: document for document in yaml.safe_load_all(file)}


def test_the_preview_settings_are_settings_and_load(monkeypatch: pytest.MonkeyPatch) -> None:
    documents = _documents()
    variables: dict[str, str] = documents["horizon-services"]["data"]
    assert set(documents["horizon-services-identity"]["data"]) == {"HORIZON_OIDC_ISSUER"} <= set(variables)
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
@pytest.mark.whole
def test_every_queue_the_worker_knows_has_one_worker(env: str) -> None:
    defaults = yaml.safe_load(CHART.read_text(encoding="utf-8"))
    values = yaml.safe_load((ENVIRONMENTS / env / "worker.values.yaml").read_text(encoding="utf-8"))["worker"]
    assert set(values["dedicated"]) <= set(defaults["dedicated"])  # an environment sizes them, and adds none
    queues = [queue["name"] for queue in values["queues"]]
    queues += [worker["queue"] for worker in defaults["dedicated"].values()]

    assert sorted(queues) == sorted([*REGISTRY, *LAZY_REGISTRY])


def test_a_queue_without_a_worker_is_noticed() -> None:
    rules = yaml.safe_load((ENVIRONMENTS.parent / "observability/alerts/workers.yaml").read_text(encoding="utf-8"))
    (unserved,) = [rule for rule in rules["groups"][0]["rules"] if rule["alert"] == "WorkerQueueUnserved"]

    watched = re.findall(r'absent_over_time\(temporal_num_pollers\{task_queue="([\w-]+)"\}', unserved["expr"])
    assert sorted(watched) == sorted([*REGISTRY, *LAZY_REGISTRY])


def test_the_queues_check_waits_for_every_worker_of_its_own_and_fails_on_another_end() -> None:
    spec = importlib.util.spec_from_file_location("queues_check", Path(__file__).parent / "migrations/queues.py")
    assert spec is not None and spec.loader is not None
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    dedicated = yaml.safe_load(CHART.read_text(encoding="utf-8"))["dedicated"]

    # The projection's work is the workflow check's: a run is published after its load.
    assert set(check.QUEUES) == {worker["queue"] for worker in dedicated.values()} - {PROJECTION_QUEUE}
    assert check.pending([]) == list(check.QUEUES)
    assert check.pending([(queue, "t", "COMPLETED") for queue in check.QUEUES[1:]]) == [check.QUEUES[0]]
    assert check.pending([(queue, "t", "RUNNING") for queue in check.QUEUES]) == list(check.QUEUES)
    with pytest.raises(check.CheckFailed, match="TIMED_OUT"):
        check.pending([(queue, "t", "COMPLETED") for queue in check.QUEUES] + [(check.QUEUES[0], "t", "TIMED_OUT")])
