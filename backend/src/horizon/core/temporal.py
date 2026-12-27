"""Temporal client from the settings: the Temporal gRPC API is the contract on every substrate (ADR-0017).

| Environment | Server | Connection |
|---|---|---|
| `local`, `ci` | Compose dev server | `127.0.0.1:7233`, namespace `default`, plaintext |
| `sandbox` | Self-hosted chart in the cluster | in-cluster address, namespace `horizon-sandbox`, plaintext |
| `dev`, `staging`, `production` | Temporal Cloud | `<namespace>.<account>.tmprl.cloud:7233`, mTLS |

Connect once per process and share the client: it is safe for concurrent use and multiplexes one gRPC
connection. The certificate and key are read at start, so a rotated certificate takes effect on restart.

Every client encrypts workflow payloads, and the message and stack trace of every failure, with the tenant's
key (horizon.core.workflows.codec): without a key
service and `HORIZON_TENANT_KEY_PATTERN`, no client connects, so a payload is never sent in plaintext.

Every client carries the trace of whoever starts a workflow into the workflow and its activities
(12-observability-and-reliability §2): the API puts it in the start's headers, and a worker built on a
client inherits its interceptor. A worker also passes `build_runtime(settings)`, so the SDK's own metrics
leave over the same OTLP endpoint as the rest of its telemetry.
"""

from __future__ import annotations

import socket
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING

from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.converter import DataConverter, DefaultFailureConverterWithEncodedAttributes
from temporalio.runtime import OpenTelemetryConfig, Runtime, TelemetryConfig
from temporalio.service import TLSConfig

from horizon.core.platform.key_service import key_service_from_settings
from horizon.core.settings import ENV_PREFIX, SettingsError
from horizon.core.workflows.codec import TenantKeys, TenantPayloadCodec

if TYPE_CHECKING:
    from horizon.core.settings import Settings


@dataclass(frozen=True, slots=True)
class TemporalTarget:
    address: str
    namespace: str
    tls: TLSConfig | None = field(default=None, repr=False)  # holds the private key


def temporal_target(settings: Settings) -> TemporalTarget:
    """Where and how to connect. Raises `SettingsError` when Temporal is not configured."""
    if settings.temporal_address is None or settings.temporal_namespace is None:
        raise SettingsError(f"Temporal is not configured; set {ENV_PREFIX}TEMPORAL_ADDRESS")
    tls = None
    if settings.temporal_tls_cert is not None and settings.temporal_tls_key is not None:
        tls = TLSConfig(
            client_cert=settings.temporal_tls_cert.get_secret_value().strip().encode(),
            client_private_key=settings.temporal_tls_key.get_secret_value().strip().encode(),
        )
    return TemporalTarget(settings.temporal_address, settings.temporal_namespace, tls)


METRIC_PERIOD = timedelta(seconds=60)  # as often as the process's own metrics
# Seconds. The SDK's own buckets jump from 10 to 100, too coarse for the 30 s at which workers are added
# (12-observability-and-reliability §6). The core takes the metric's name without its `temporal_` prefix.
LATENCY_BUCKETS = {"activity_schedule_to_start_latency": (0.1, 0.5, 1, 5, 10, 20, 30, 45, 60, 120, 300, 1000)}


def runtime_telemetry(settings: Settings) -> TelemetryConfig:
    """What the SDK core exports: its metrics, to the OTLP endpoint; nothing without one."""
    if settings.otlp_endpoint is None:
        return TelemetryConfig(metrics=None)
    # Unlike the Python exporters, the core speaks gRPC unless told otherwise and takes the signal's full URL.
    metrics = OpenTelemetryConfig(
        url=f"{settings.otlp_endpoint.rstrip('/')}/v1/metrics",
        http=True,
        durations_as_seconds=True,
        metric_periodicity=METRIC_PERIOD,
        histogram_bucket_overrides=LATENCY_BUCKETS,
    )
    # The core names no process: without this resource attribute, which Prometheus turns into the label `instance`, two
    # replicas of a worker would write one series over each other.
    return TelemetryConfig(metrics=metrics, global_tags={"service.instance.id": socket.gethostname()})


def build_runtime(settings: Settings) -> Runtime:
    """The SDK runtime of a process that reports the SDK's metrics. Build it once and hand it to `connect`."""
    return Runtime(telemetry=runtime_telemetry(settings))


def tenant_keys(settings: Settings) -> TenantKeys | None:
    """The tenants' data keys, or None when the key service or the tenant key pattern is not configured."""
    keys = key_service_from_settings(settings)
    if keys is None or settings.tenant_key_pattern is None:
        return None
    return TenantKeys(keys, settings.tenant_key_pattern)


def payload_codec(settings: Settings) -> TenantPayloadCodec:
    """The codec of every payload. Raises `SettingsError` when the key service or the tenant key pattern is not
    configured."""
    keys = tenant_keys(settings)
    if keys is None:
        raise SettingsError(
            f"workflow payloads are encrypted; set {ENV_PREFIX}KEY_SERVICE and {ENV_PREFIX}TENANT_KEY_PATTERN"
        )
    return TenantPayloadCodec(keys)


async def connect(settings: Settings, *, lazy: bool = False, runtime: Runtime | None = None) -> Client:
    """A client of the configured server. `lazy`: connect on the first call instead of now, so a process that
    only sometimes starts workflows (the API) starts while Temporal is down; that call then fails instead."""
    target = temporal_target(settings)
    # Failure messages and stack traces may hold values: they travel encrypted too, inside the failure.
    converter = replace(
        DataConverter.default,
        payload_codec=payload_codec(settings),
        failure_converter_class=DefaultFailureConverterWithEncodedAttributes,
    )
    return await Client.connect(
        target.address,
        namespace=target.namespace,
        tls=target.tls or False,
        lazy=lazy,
        runtime=runtime,
        interceptors=[TracingInterceptor()],
        data_converter=converter,
    )
