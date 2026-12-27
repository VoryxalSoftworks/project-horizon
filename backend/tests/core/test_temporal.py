"""Temporal connection settings: dev server locally, in-cluster on sandbox, Temporal Cloud with mTLS."""

import asyncio
import socket
from datetime import timedelta
from pathlib import Path

import pytest
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.runtime import OpenTelemetryConfig

from horizon.core.settings import SettingsError, load_settings
from horizon.core.temporal import build_runtime, runtime_telemetry, temporal_target
from horizon.core.workflows.codec import TenantPayloadCodec

CERT = "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"
KEY = "-----BEGIN PRIVATE KEY-----\nMIIEfake-private-material\n-----END PRIVATE KEY-----\n"


def test_local_defaults_point_at_the_dev_server() -> None:
    target = temporal_target(load_settings())

    assert (target.address, target.namespace, target.tls) == ("127.0.0.1:7233", "default", None)


def test_sandbox_reaches_the_in_cluster_server_without_tls(deployed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("HORIZON_TEMPORAL_ADDRESS", "temporal-frontend.temporal.svc:7233")
    monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", "horizon-sandbox")

    target = temporal_target(load_settings())

    assert (target.address, target.namespace, target.tls) == (
        "temporal-frontend.temporal.svc:7233",
        "horizon-sandbox",
        None,
    )


def test_temporal_cloud_uses_mtls_from_mounted_files(
    deployed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "HORIZON_TEMPORAL_TLS_CERT").write_text(CERT, encoding="utf-8")
    (tmp_path / "HORIZON_TEMPORAL_TLS_KEY").write_text(KEY, encoding="utf-8")
    monkeypatch.setenv("HORIZON_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("HORIZON_TEMPORAL_ADDRESS", "horizon-dev.a1b2c.tmprl.cloud:7233")
    monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", "horizon-dev.a1b2c")

    target = temporal_target(load_settings())

    assert target.tls is not None
    assert target.tls.client_cert == CERT.strip().encode()
    assert target.tls.client_private_key == KEY.strip().encode()
    assert "private-material" not in repr(target)
    assert "private-material" not in repr(load_settings())


@pytest.mark.parametrize("only", ["HORIZON_TEMPORAL_TLS_CERT", "HORIZON_TEMPORAL_TLS_KEY"])
def test_mtls_needs_both_certificate_and_key(monkeypatch: pytest.MonkeyPatch, only: str) -> None:
    monkeypatch.setenv(only, KEY)

    with pytest.raises(SettingsError) as error:
        load_settings()

    assert "HORIZON_TEMPORAL_TLS_CERT" in str(error.value) and "HORIZON_TEMPORAL_TLS_KEY" in str(error.value)
    assert "private-material" not in str(error.value)


def test_an_address_needs_a_namespace(deployed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_TEMPORAL_ADDRESS", "temporal-frontend.temporal.svc:7233")

    with pytest.raises(SettingsError, match="HORIZON_TEMPORAL_NAMESPACE"):
        load_settings()


def test_a_deployed_environment_without_temporal_is_not_configured(deployed: None) -> None:
    settings = load_settings()

    assert not settings.temporal_configured
    with pytest.raises(SettingsError, match="HORIZON_TEMPORAL_ADDRESS"):
        temporal_target(settings)


def test_temporal_cloud_environments_refuse_plaintext(deployed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_TEMPORAL_ADDRESS", "horizon-staging.a1b2c.tmprl.cloud:7233")
    monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", "horizon-staging.a1b2c")

    with pytest.raises(SettingsError, match="HORIZON_TEMPORAL_TLS_CERT"):
        load_settings()


def test_another_local_server_needs_its_namespace_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_TEMPORAL_ADDRESS", "temporal.other:7233")

    with pytest.raises(SettingsError, match="HORIZON_TEMPORAL_NAMESPACE"):
        load_settings()


@pytest.mark.parametrize("mtls", [False, True])
def test_connect_passes_the_target_to_the_client(
    deployed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mtls: bool
) -> None:
    from temporalio.client import Client

    from horizon.core.temporal import connect

    monkeypatch.setenv("HORIZON_ENVIRONMENT", "dev" if mtls else "sandbox")
    monkeypatch.setenv("HORIZON_TEMPORAL_ADDRESS", "temporal.example:7233")
    monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", "horizon-x")
    monkeypatch.setenv("HORIZON_KEY_SERVICE", "aws-kms")
    monkeypatch.setenv("HORIZON_KMS_REGION", "sa-east-1")
    monkeypatch.setenv("HORIZON_TENANT_KEY_PATTERN", "alias/horizon-x-tenant-{tenant_id}")
    if mtls:
        (tmp_path / "HORIZON_TEMPORAL_TLS_CERT").write_text(CERT, encoding="utf-8")
        (tmp_path / "HORIZON_TEMPORAL_TLS_KEY").write_text(KEY, encoding="utf-8")
        monkeypatch.setenv("HORIZON_SECRETS_DIR", str(tmp_path))
    calls: list[tuple[str, dict[str, object]]] = []

    async def fake_connect(address: str, **kwargs: object) -> str:
        calls.append((address, kwargs))
        return "client"

    monkeypatch.setattr(Client, "connect", fake_connect)

    assert asyncio.run(connect(load_settings())) == "client"
    ((address, kwargs),) = calls
    assert (address, kwargs["namespace"]) == ("temporal.example:7233", "horizon-x")
    assert [type(interceptor) for interceptor in kwargs["interceptors"]] == [TracingInterceptor]  # type: ignore[attr-defined]
    assert kwargs["runtime"] is None  # the SDK default, unless the process brings its own
    assert isinstance(kwargs["data_converter"].payload_codec, TenantPayloadCodec)  # type: ignore[attr-defined]
    if mtls:
        assert kwargs["tls"] == temporal_target(load_settings()).tls
    else:
        assert kwargs["tls"] is False


def test_the_worker_runtime_exports_sdk_metrics_over_otlp_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_OTLP_ENDPOINT", "http://127.0.0.1:4318/")
    settings = load_settings()

    metrics = runtime_telemetry(settings).metrics

    assert isinstance(metrics, OpenTelemetryConfig)
    assert (metrics.url, metrics.http) == ("http://127.0.0.1:4318/v1/metrics", True)  # the SDK defaults to gRPC
    assert metrics.durations_as_seconds and metrics.metric_periodicity == timedelta(seconds=60)
    assert metrics.histogram_bucket_overrides is not None
    assert 30 in metrics.histogram_bucket_overrides["activity_schedule_to_start_latency"]  # the scaling threshold


def test_the_metrics_of_two_replicas_are_two_series(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_OTLP_ENDPOINT", "http://127.0.0.1:4318")

    assert runtime_telemetry(load_settings()).global_tags == {
        "service.instance.id": socket.gethostname()  # a pod's name
    }


def test_the_runtime_is_built_with_the_exporter_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    import horizon.core.temporal as temporal_module

    monkeypatch.setenv("HORIZON_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    settings = load_settings()
    built: list[object] = []
    monkeypatch.setattr(temporal_module, "Runtime", lambda *, telemetry: built.append(telemetry))

    build_runtime(settings)

    assert built == [runtime_telemetry(settings)]


def test_without_an_endpoint_the_runtime_exports_no_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_OTLP_ENDPOINT", "")  # local environments default to the stack's collector

    assert runtime_telemetry(load_settings()).metrics is None


def test_no_client_connects_without_the_payload_codec(deployed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from horizon.core.temporal import connect

    monkeypatch.setenv("HORIZON_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("HORIZON_TEMPORAL_ADDRESS", "temporal.example:7233")
    monkeypatch.setenv("HORIZON_TEMPORAL_NAMESPACE", "horizon-x")

    with pytest.raises(SettingsError, match="TENANT_KEY_PATTERN"):
        asyncio.run(connect(load_settings()))


@pytest.mark.parametrize("pattern", ["alias/fixed", "a-{tenant_id}-{tenant_id}", "a-{tenant_id}-{x}"])
def test_the_tenant_key_pattern_names_the_tenant_once(monkeypatch: pytest.MonkeyPatch, pattern: str) -> None:
    monkeypatch.setenv("HORIZON_TENANT_KEY_PATTERN", pattern)
    with pytest.raises(SettingsError, match="TENANT_KEY_PATTERN"):
        load_settings()
