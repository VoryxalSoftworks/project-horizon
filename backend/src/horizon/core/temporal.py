"""Temporal client from the settings: the Temporal gRPC API is the contract on every substrate (ADR-0017).

| Environment | Server | Connection |
|---|---|---|
| `local`, `ci` | Compose dev server | `127.0.0.1:7233`, namespace `default`, plaintext |
| `sandbox` | Self-hosted chart in the cluster | in-cluster address, namespace `horizon-sandbox`, plaintext |
| `dev`, `staging`, `production` | Temporal Cloud | `<namespace>.<account>.tmprl.cloud:7233`, mTLS |

Connect once per process and share the client: it is safe for concurrent use and multiplexes one gRPC
connection. The certificate and key are read at start, so a rotated certificate takes effect on restart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from temporalio.client import Client
from temporalio.service import TLSConfig

from horizon.core.settings import ENV_PREFIX, SettingsError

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


async def connect(settings: Settings, *, lazy: bool = False) -> Client:
    """A client of the configured server. `lazy`: connect on the first call instead of now, so a process that
    only sometimes starts workflows (the API) starts while Temporal is down; that call then fails instead."""
    target = temporal_target(settings)
    return await Client.connect(target.address, namespace=target.namespace, tls=target.tls or False, lazy=lazy)
