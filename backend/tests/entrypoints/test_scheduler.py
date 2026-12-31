"""The scheduler's process (#279, ADR-0020): the credentials it takes, how it stops, and what it reports. Its work on
the database is in tests/migrations/test_schedules.py."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from horizon.core.platform.key_service import KeyServiceError
from horizon.core.platform.local_keys import LocalKeyService
from horizon.core.schedules import Tick
from horizon.core.settings import Settings, SettingsError, load_settings
from horizon.entrypoints import scheduler

DEPLOYED = {
    "HORIZON_ENVIRONMENT": "dev",
    "HORIZON_PG_HOST": "db.example.test",
    "HORIZON_PG_USER": "api_rt",
    "HORIZON_PG_PASSWORD": "synthetic",
    "HORIZON_TEMPORAL_ADDRESS": "temporal.example.test:7233",
    "HORIZON_TEMPORAL_NAMESPACE": "horizon-dev",
    "HORIZON_TEMPORAL_TLS_CERT": "synthetic",
    "HORIZON_TEMPORAL_TLS_KEY": "synthetic",
    "HORIZON_KEY_SERVICE": "aws-kms",
    "HORIZON_GRANT_KEY": "alias/horizon-dev-tenant-grants",
    "HORIZON_TENANT_KEY_PATTERN": "alias/horizon-dev-tenant-{tenant_id}",
    "HORIZON_OTLP_ENDPOINT": "http://collector.example.test:4318",
}


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Settings]:
    def load(**more: str) -> Settings:
        for name, value in {**DEPLOYED, **more}.items():
            monkeypatch.setenv(name, value)
        return load_settings()

    return load


def test_its_own_secret_is_enough(deployed: Callable[..., Settings]) -> None:
    scheduler.refuse_other_credentials(deployed())


@pytest.mark.parametrize(
    "more",
    [
        {"HORIZON_S3_ACCESS_KEY": "synthetic"},
        {"HORIZON_S3_SECRET_KEY": "synthetic"},
        {"HORIZON_CACHE_URL": "redis://cache.example.test:6379/0"},
        {"HORIZON_CH_KEY": "alias/horizon-dev-clickhouse"},
        {"HORIZON_CH_URL": "https://clickhouse.example.test:8443", "HORIZON_CH_KEY": "alias/horizon-dev-clickhouse"},
        {"HORIZON_CH_ADMIN_USER": "admin"},
        {"HORIZON_CH_ADMIN_PASSWORD": "synthetic"},
        {"HORIZON_GATEWAY_AGENT_CA_KEY": "synthetic", "HORIZON_GATEWAY_AGENT_CA": "synthetic"},
        {"HORIZON_KEYCLOAK_PROVISIONER_SECRET": "synthetic"},
        {"HORIZON_KEYCLOAK_MEMBERS_SECRET": "synthetic"},
        {"HORIZON_SMTP_USER": "horizon", "HORIZON_SMTP_PASSWORD": "synthetic"},
        {"HORIZON_TENANT_KEY_POLICY": '{"Statement": [], "For": "{tenant_id}"}'},
    ],
    ids=lambda more: next(iter(more)),
)
def test_it_refuses_credentials_that_are_not_its_own(
    deployed: Callable[..., Settings], more: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SettingsError) as refused:
        scheduler.refuse_other_credentials(deployed(**more))

    assert "synthetic" not in str(refused.value)
    assert scheduler.main() == 2  # and the process ends with it, before it connects to anything
    assert str(refused.value) in capsys.readouterr().err


class Engine:
    async def dispose(self) -> None: ...


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
    yield reader
    provider.shutdown()


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The scheduler without a database or Temporal; its ready file."""
    path = tmp_path / "ready"

    async def connect(settings: Settings) -> object:
        return object()

    async def lag(engine: object) -> timedelta:
        return timedelta(seconds=42)

    async def stuck(engine: object, **_: object) -> dict[str, int]:
        return {"daily-usage": 2}

    monkeypatch.setattr(scheduler, "READY_FILE", path)
    monkeypatch.setattr(scheduler, "TICK_SECONDS", 0.01)
    monkeypatch.setattr(scheduler, "create_database_engine", lambda settings: Engine())
    monkeypatch.setattr(scheduler, "connect", connect)
    monkeypatch.setattr(scheduler, "due_lag", lag)
    monkeypatch.setattr(scheduler, "stuck_work", stuck)
    return path


def points(reader: InMemoryMetricReader) -> dict[tuple[str, str], float]:
    data = reader.get_metrics_data()
    assert data is not None
    return {
        (metric.name.removeprefix("horizon.scheduler."), str((point.attributes or {}).get("kind", ""))): point.value
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in metric.data.data_points
        if hasattr(point, "value")
    }


def test_it_is_ready_and_reports_once_a_tick_has_worked(
    ready: Path, reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready.touch()  # of the container before this one
    seen: list[tuple[bool, dict[tuple[str, str], float]]] = []
    stop = asyncio.Event()

    async def ticks(*_: object, **__: object) -> Tick:
        seen.append((ready.exists(), points(reader)))
        if len(seen) == 1:
            raise ConnectionError("the database is down")
        if len(seen) == 3:
            stop.set()
        return Tick(started=3, failed=1, full=False)

    monkeypatch.setattr(scheduler, "run_due", ticks)
    asyncio.run(scheduler.run_scheduler(load_settings(), stop))

    (_, first), (after_failure, failed), (after_success, worked) = seen
    assert (after_failure, after_success) == (False, True)
    assert (first["starts", ""], first["failures", ""]) == (0, 0)  # so a first failure is an increase
    assert ("last_tick", "") not in failed
    assert worked["last_tick", ""] > 0
    assert (worked["starts", ""], worked["failures", ""], worked["lag", ""]) == (3, 1, 42)
    assert (worked["stuck", "daily-usage"], worked["stuck", "daily-audit"]) == (2, 0)


def test_a_grant_key_it_may_not_use_stops_it_before_a_tick(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(self: LocalKeyService, key_ref: str, message: bytes) -> bytes:
        raise KeyServiceError("the key service refused the key")

    async def tick(*_: object, **__: object) -> Tick:
        raise AssertionError("no tick without a key")

    monkeypatch.setattr(LocalKeyService, "sign", refused)
    monkeypatch.setattr(scheduler, "run_due", tick)
    with pytest.raises(KeyServiceError):
        asyncio.run(scheduler.run_scheduler(load_settings()))

    assert not ready.exists()


def test_it_refuses_to_start_without_the_caps_of_forecast_runs(
    deployed: Callable[..., Settings], capsys: pytest.CaptureFixture[str]
) -> None:
    deployed(HORIZON_LIMITS_SERIES_PER_RUN="5000")
    assert scheduler.main() == 2
    assert "missing HORIZON_LIMITS_RUN_CONCURRENCY" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM handlers")
def test_a_stop_during_the_connection_is_heard(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def connect(settings: Settings) -> Any:  # noqa: ANN401
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0)
        return object()

    async def tick(*_: object, **__: object) -> Tick:
        raise AssertionError("it was told to stop before its first tick")

    monkeypatch.setattr(scheduler, "connect", connect)
    monkeypatch.setattr(scheduler, "run_due", tick)
    asyncio.run(asyncio.wait_for(scheduler.run_scheduler(load_settings()), timeout=5))
