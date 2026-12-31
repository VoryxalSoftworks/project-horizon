"""The provisioner's process (issue #550, ADR-0031): the credentials it takes, and that no other process takes them. Its
work is in tests/migrations/test_tenant_requests.py."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from pydantic import SecretStr

from horizon.core.clickhouse import ClickHouse, TenantIdentities
from horizon.core.db_roles import API, PROVISIONER, WORKER
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.entrypoints import provisioner, scheduler, worker
from horizon.entrypoints.api import create_app as create_api
from horizon.modules.tenancy import api as tenancy
from horizon_console.app import create_app as create_console
from horizon_gateway.app import create_app as create_gateway

OWN = {
    "HORIZON_ENVIRONMENT": "production",
    "HORIZON_PG_HOST": "db.example.test",
    "HORIZON_PG_USER": PROVISIONER,
    "HORIZON_PG_PASSWORD": "synthetic",
    "HORIZON_OIDC_ISSUER": "https://id.example.test/realms/horizon",
    "HORIZON_KEYCLOAK_PROVISIONER_SECRET": "synthetic",
    "HORIZON_KEY_SERVICE": "aws-kms",
    "HORIZON_TENANT_KEY_PATTERN": "alias/horizon-production-tenant-{tenant_id}",
    "HORIZON_TENANT_KEY_POLICY": '{"Statement": [], "For": "{tenant_id}"}',
}
CHART = Path(__file__).resolve().parents[3] / "infra/helm/horizon/templates/provisioner.yaml"
OTHERS = {
    "cache_url": "redis://cache.example.test:6379/0",
    "ch_admin_user": "admin",
    "ch_admin_password": "synthetic",
    "ch_key": "alias/horizon-production-clickhouse",
    "ch_url": "https://clickhouse.example.test:8443",
    "gateway_agent_ca_key": "synthetic",
    "grant_key": "alias/horizon-production-tenant-grants",
    "keycloak_members_secret": "synthetic",
    "keycloak_supplier_accounts_secret": "synthetic",
    "local_key": "c3ludGhldGljLXN5bnRoZXRpYy1zeW50aGV0aWMhISE=",
    "plan_key": "alias/horizon-production-agent-plans",
    "s3_access_key": "synthetic",
    "s3_secret_key": "synthetic",
    "smtp_password": "synthetic",
    "temporal_tls_cert": "synthetic",
    "temporal_tls_key": "synthetic",
}
NEEDS = {  # settings that make no sense alone
    "ch_url": {"HORIZON_CH_KEY": "alias/horizon-production-clickhouse"},
    "gateway_agent_ca_key": {"HORIZON_GATEWAY_AGENT_CA": "synthetic"},
    "smtp_password": {"HORIZON_SMTP_USER": "horizon"},
    "temporal_tls_cert": {"HORIZON_TEMPORAL_TLS_KEY": "synthetic"},
    "temporal_tls_key": {"HORIZON_TEMPORAL_TLS_CERT": "synthetic"},
}

Load = Callable[..., Settings]


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> Load:
    def load(without: str = "", **more: str) -> Settings:
        for name, value in {**OWN, **more}.items():
            monkeypatch.setenv(name, value)
        if without:
            monkeypatch.delenv(without)
        return load_settings()

    return load


def test_its_own_secret_is_enough(deployed: Load) -> None:
    provisioner.check_credentials(deployed())


def test_what_the_chart_gives_is_enough_to_start(deployed: Load) -> None:
    """Each setting that the process needs is one that the chart names (tools/tests/test_provisioner_deployment.py)."""
    named = set(re.findall(r'(?:name: |")(HORIZON_[A-Z_]+)', CHART.read_text(encoding="utf-8")))

    assert set(OWN) <= named
    assert not {f"HORIZON_{name.upper()}" for name in OTHERS} & named


@pytest.mark.parametrize("name", OTHERS)
def test_it_refuses_each_credential_of_another_process(
    deployed: Load, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = deployed(**{f"HORIZON_{name.upper()}": OTHERS[name], **NEEDS.get(name, {})})

    with pytest.raises(SettingsError, match=f"HORIZON_{name.upper()}") as refused:
        provisioner.check_credentials(settings)

    assert "synthetic" not in str(refused.value)
    assert provisioner.main() == 2  # and the process ends with it, before it connects to anything
    assert str(refused.value) in capsys.readouterr().err


def test_every_secret_setting_is_refused_or_its_own() -> None:
    """A secret added for another process joins the list above, or this test names it."""
    secret = {name for name, field in Settings.model_fields.items() if "SecretStr" in str(field.annotation)}
    assert secret - set(OTHERS) == {"pg_password", "keycloak_provisioner_secret"}


def test_it_can_derive_no_password(deployed: Load) -> None:
    """With all that it may hold: not one of a tenant, of retention or of what makes tenants' users."""
    settings = deployed(HORIZON_KMS_REGION="us-east-1")
    assert TenantIdentities.from_settings(settings) is None and ClickHouse.from_settings(settings) is None


@pytest.mark.parametrize(
    "name",
    [
        "HORIZON_OIDC_ISSUER",
        "HORIZON_KEYCLOAK_PROVISIONER_SECRET",
        "HORIZON_TENANT_KEY_PATTERN",
        "HORIZON_TENANT_KEY_POLICY",
    ],
)
def test_it_does_not_start_without_one_of_its_own(deployed: Load, name: str) -> None:
    with pytest.raises(SettingsError, match=name):
        provisioner.check_credentials(deployed(without=name))


@pytest.mark.parametrize("role", [API, WORKER, "horizon"])
def test_it_connects_as_its_own_database_role_only(deployed: Load, role: str) -> None:
    with pytest.raises(SettingsError, match="HORIZON_PG_USER"):
        provisioner.check_credentials(deployed(HORIZON_PG_USER=role))


def test_sandbox_may_lack_the_key_service(deployed: Load, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in OWN:
        if name.startswith(("HORIZON_KEY_S", "HORIZON_TENANT")):
            monkeypatch.delenv(name, raising=False)
    kept = {name: value for name, value in OWN.items() if not name.startswith("HORIZON_KEY_S")}
    kept = {name: value for name, value in kept.items() if not name.startswith("HORIZON_TENANT")}
    for name, value in {**kept, "HORIZON_ENVIRONMENT": "sandbox"}.items():
        monkeypatch.setenv(name, value)

    provisioner.check_credentials(load_settings())


def _process(name: str) -> Callable[[Settings], Any]:
    if name in worker.REGISTRY or name in worker.LAZY_REGISTRY:
        return lambda settings: worker.refuse_other_credentials(settings, name)
    return {
        "api": create_api,
        "console": create_console,
        "gateway": create_gateway,
        "scheduler": scheduler.refuse_other_credentials,
    }[name]


@pytest.mark.parametrize("credential", ["keycloak_provisioner_secret", "tenant_key_policy"])
@pytest.mark.parametrize("process", ["api", "console", "gateway", "scheduler", *worker.REGISTRY, *worker.LAZY_REGISTRY])
def test_every_other_process_refuses_the_provisioners(process: str, credential: str) -> None:
    # Deployed, with none of the secrets that a process may refuse first.
    names = {name for name, field in Settings.model_fields.items() if "SecretStr" in str(field.annotation)}
    bare = {**dict.fromkeys(names), "ch_admin_user": None, "environment": "production", "otlp_endpoint": None}
    held = "synthetic" if credential == "tenant_key_policy" else SecretStr("synthetic")
    settings = load_settings().model_copy(update={**bare, credential: held})

    with pytest.raises(SettingsError, match=f"HORIZON_{credential.upper()}"):
        _process(process)(settings)


# ---- its metrics (issue #589) ------------------------------------------------------------------------------- #


class Engine:
    async def dispose(self) -> None:
        pass


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
    yield reader
    provider.shutdown()


def points(reader: InMemoryMetricReader) -> dict[tuple[str, str], float]:
    data = reader.get_metrics_data()
    return {
        (metric.name.removeprefix("horizon.provisioner."), str((point.attributes or {}).get("state", ""))): point.value
        for resource in (data.resource_metrics if data is not None else [])
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in metric.data.data_points
        if hasattr(point, "value")
    }


def test_a_long_queue_does_not_look_like_a_process_that_stopped(
    reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Three requests in one look: what the alerts read is fresh after each attempt, not only after the last."""
    ready = tmp_path / "ready"
    clock = iter(range(1_000, 9_000, 100))  # each look at the clock is 100 s after the one before
    stop = asyncio.Event()
    left = ["done", "waiting", "failed"]
    seen: list[dict[tuple[str, str], float]] = []

    async def take(unit_of_work: object) -> object | None:
        seen.append(points(reader))
        if len(seen) == 1:
            raise ConnectionError("the database is down")
        if not left:
            stop.set()
            return None
        return SimpleNamespace(id=uuid4())

    async def attempt(*_: object) -> str:
        return left.pop(0)

    async def backlog(unit_of_work: object) -> tenancy.Backlog:
        return tenancy.Backlog(lag=10.0 * len(left), waiting=100.0 * len(left))

    async def forget(unit_of_work: object) -> int:
        return 0

    monkeypatch.setattr(provisioner, "READY_FILE", ready)
    monkeypatch.setattr(provisioner, "TICK_SECONDS", 0.01)
    monkeypatch.setattr(provisioner, "create_database_engine", lambda settings: Engine())
    monkeypatch.setattr(provisioner, "carry_out", attempt)
    # Its own clock only: the log reads the real one.
    monkeypatch.setattr(provisioner, "time", SimpleNamespace(time=lambda: float(next(clock)), monotonic=time.monotonic))
    monkeypatch.setattr(tenancy, "take_request", take)
    monkeypatch.setattr(tenancy, "request_backlog", backlog)
    monkeypatch.setattr(tenancy, "forget_requests", forget)
    asyncio.run(provisioner.run_provisioner(load_settings(local_database_role=PROVISIONER), stop))

    _, failed, first, second, third = seen
    assert ("last_tick", "") not in failed  # a look that did not work is none
    assert [each["last_tick", ""] for each in (first, second, third)] == [1_000, 1_100, 1_200]
    assert [each["lag", ""] for each in (first, second, third)] == [20, 10, 0]
    assert [each["waiting", ""] for each in (first, second, third)] == [200, 100, 0]
    assert (third["requests", "done"], third["requests", "waiting"], third["requests", "failed"]) == (1, 1, 1)
    assert ready.exists()
