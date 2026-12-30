"""Typed runtime settings, read from `HORIZON_*` environment variables.

Every process loads them once at startup with `load_settings()`. An invalid or missing value stops the
process before it serves anything, and the error names the variable without echoing its value.

The connection defaults point at the local stack (`infra/docker/compose.yaml`) and apply only in the
local environments (`local`, `ci` and the throwaway `preview` cluster). A deployed role never falls back to
local credentials: until infra sets a dependency's settings, that dependency is "not configured" and
`/readyz` says so. A partly configured dependency is an error.

Secrets reach a pod as a Kubernetes Secret (synced by External Secrets on every substrate), either as
environment variables or as files in the directory `HORIZON_SECRETS_DIR` names, one file per variable
(`HORIZON_PG_PASSWORD`, ...). An environment variable wins over a file.

Workload caps (`HORIZON_LIMITS_*`, 13-hosting-substrates-and-sandbox §5.3) have local defaults. Deployed, a
role that enforces them reads `Settings.limits` at startup, which fails unless every cap is set, so no such
role runs uncapped by accident. Roles that enforce none, such as the migration job, don't need them.

Telemetry (`HORIZON_OTLP_ENDPOINT`) defaults to the local stack's `lgtm` container in `local` only: CI and
preview run no telemetry backend. An empty value turns export off.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from horizon.core.db_roles import ADMIN, API, AUDITOR, INGEST, LOCAL_DATABASE_ROLES, OFFBOARD, WORKER, local_password
from horizon.core.permissions import ROLES

Environment = Literal["local", "ci", "preview", "sandbox", "dev", "staging", "production"]
LOCAL_ENVIRONMENTS: frozenset[str] = frozenset({"local", "ci", "preview"})
ENV_PREFIX = "HORIZON_"
SECRETS_DIR_VARIABLE = "HORIZON_SECRETS_DIR"
KeyServiceName = Literal["local", "aws-kms"]

# The PostgreSQL role whose local credentials this `load_settings` call fills in (`local_database_role`).
_local_database_role: ContextVar[str] = ContextVar("local_database_role", default=API)
_local_lake_user: ContextVar[str | None] = ContextVar("local_lake_user", default=None)

# Values of the local stack in infra/docker/compose.yaml; synthetic, never used outside the local environments.
# 127.0.0.1, not localhost: the stack binds IPv4 only, and localhost may try ::1 first and stall.
_LOCAL_DEFAULTS: dict[str, str] = {
    "pg_host": "127.0.0.1",  # user and password: the process's own role (`load_settings(local_database_role=)`)
    "cache_url": "redis://127.0.0.1:6379/0",
    "s3_endpoint": "http://127.0.0.1:9900",
    "s3_bucket": "horizon-lake-local",  # horizon-lake-{env}-{region} deployed (02-data-platform §3)
    "key_service": "local",
    "local_key": base64.b64encode(b"horizon-local-key-not-a-secret!!").decode(),
    "grant_key": "local-tenant-grants",  # a name only: the local key service derives its MAC key itself
    "plan_key": "local-agent-plans",  # a name only, as the grant key
    "tenant_key_pattern": "local-tenant-{tenant_id}",  # names only: the local key service binds each
    # Caps for a laptop: the synthetic `large` profile fits in one run.
    "limits_series_per_run": "200000",
    "limits_run_concurrency": "1",
    "limits_tenants": "10",
    "limits_upload_mb": "50",
    "temporal_address": "127.0.0.1:7233",  # the Compose dev server
    "temporal_namespace": "default",
    "oidc_issuer": "http://127.0.0.1:8080/realms/horizon",  # the Compose Keycloak, realm infra/keycloak
    # The platform admins' realm (ADR-0031), by a name: a browser takes no security key from a page at an IP address.
    # tools/keycloak_local.py gives the realm this address. Its keys are read from 127.0.0.1, like everything else.
    "platform_oidc_issuer": "http://localhost:8080/realms/horizon-platform",
    "platform_oidc_jwks_url": "http://127.0.0.1:8080/realms/horizon-platform/protocol/openid-connect/certs",
    # The provisioner's client secret in the Compose Keycloak; `make up` sets it (tools/keycloak_local.py).
    "keycloak_provisioner_secret": "horizon-provisioner-local-not-a-secret",
    "keycloak_members_secret": "horizon-members-local-not-a-secret",  # the identity worker's client, set the same way
    "web_url": "http://localhost:5173/",  # the web app's dev server
    "supplier_oidc_issuer": "http://127.0.0.1:8080/realms/horizon-suppliers",  # suppliers' people (ADR-0036)
    "keycloak_supplier_accounts_secret": "horizon-supplier-accounts-local-not-a-secret",  # set the same way
    "portal_url": "http://localhost:5175/",  # the supplier portal's dev server
    "smtp_host": "127.0.0.1",  # the Compose Mailpit: nothing leaves the machine
    "smtp_port": "1025",
    "smtp_from": "no-reply@horizon.localhost",
    "ch_url": "http://127.0.0.1:8123",  # the Compose ClickHouse
    "ch_key": "local-clickhouse-passwords",  # a name only: the local key service derives its MAC key itself
    "ch_provisioner_password": "horizon-provisioner-local-not-a-secret",  # `make migrate` makes its user with it
    "audit_lock_days": "1",  # a laptop's audit digests stay locked a day, not five years: a volume reset clears them
}
# The Compose ClickHouse's administrator (CLICKHOUSE_USER / CLICKHOUSE_PASSWORD): only the `admin` role gets it.
LOCAL_CLICKHOUSE_ADMIN = ("horizon", "horizon")
# Only `local` runs the telemetry backend (the `lgtm` service of the local stack).
_LOCAL_ONLY_DEFAULTS: dict[str, str] = {"otlp_endpoint": "http://127.0.0.1:4318"}
# Environments on the aws-managed substrate, whose Temporal is Temporal Cloud (13-hosting-substrates §3).
_TEMPORAL_CLOUD = frozenset({"dev", "staging", "production"})
_LIMITS = ("limits_series_per_run", "limits_run_concurrency", "limits_tenants", "limits_upload_mb")

# Object storage identities of the local stack (tools/lake_local.py creates them on MinIO). Each runtime has
# its own, limited to its prefixes by infra/lake/policies/<runtime>.json; the root user is for setup only.
LOCAL_LAKE_ROOT = ("horizon", "horizon-local")  # compose MINIO_ROOT_USER and MINIO_ROOT_PASSWORD
LOCAL_LAKE_USERS: dict[str, str] = {  # PostgreSQL role → lake user
    API: "horizon-api",
    WORKER: "horizon-worker",
    INGEST: "horizon-gateway",
    AUDITOR: "horizon-audit",
    OFFBOARD: "horizon-offboard",  # the job that erases a closed tenant: lists and deletes, reads nothing
}
# The audit worker's bucket: the sealed days' digests, under Object Lock (08 §10). Its own bucket, never the lake.
LOCAL_AUDIT_BUCKET = "horizon-audit-local"  # horizon-audit-{env}-{region} deployed
# The benchmark harness has no database role: its own lake user reads only benchmarks/public/
# (infra/lake/policies/benchmark.json), through `load_settings(local_lake_user=)`.
LOCAL_BENCHMARK_LAKE_USER = "horizon-benchmark"


def local_lake_credentials(role: str) -> tuple[str, str] | None:
    """The synthetic lake credentials of the local process acting as `role`: root for the administrator, which
    sets the lake up, and None for a role that never touches the lake (the migrations)."""
    if role == ADMIN:
        return LOCAL_LAKE_ROOT
    user = LOCAL_LAKE_USERS.get(role)
    return local_lake_user_credentials(user) if user is not None else None


def local_lake_user_credentials(user: str) -> tuple[str, str]:
    """The synthetic credentials of the local stack's lake user `user`."""
    return (user, f"{user}-local")


@dataclass(frozen=True, slots=True)
class Limits:
    """Workload caps of this environment (13-hosting-substrates-and-sandbox §5.3)."""

    series_per_run: int
    run_concurrency: int  # forecast runs at once
    tenants: int
    upload_mb: int


class SettingsError(Exception):
    """The environment does not describe a valid configuration. The message never contains values."""


_WEB_ADDRESSES = (
    *("oidc_issuer", "oidc_jwks_url", "platform_oidc_issuer", "platform_oidc_jwks_url"),
    *("supplier_oidc_issuer", "supplier_oidc_jwks_url", "web_url", "portal_url"),
)


class Settings(BaseSettings):
    """Configuration of one Horizon process. Immutable once loaded."""

    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, extra="ignore", frozen=True)

    environment: Environment = "local"
    commit: str = "unknown"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Connection settings: None means "not configured" (deployed roles whose infra doesn't set them yet).
    pg_host: str | None = None
    pg_port: int = Field(default=5432, ge=1, le=65535)
    pg_database: str = "horizon"
    pg_user: str | None = None
    pg_password: SecretStr | None = None
    # One work pool per process (horizon.core.database.create_database_engine), plus three connections of
    # the API: its readiness probe, and two for the records of started runs (horizon.entrypoints.api). Size it so
    # that pods × (size + overflow + 3) stays under the server's
    # max_connections for the role.
    pg_pool_size: int = Field(default=10, gt=0, le=200)
    pg_pool_max_overflow: int = Field(default=5, ge=0, le=200)
    pg_pool_timeout_seconds: float = Field(default=5.0, gt=0, le=60)  # wait for a free connection, then fail
    # Server-side limits on every connection: no query, and no transaction left open, holds a connection and
    # its locks for ever. The tenant lives in the transaction (SET LOCAL), so a stuck one is a stuck tenant.
    pg_statement_timeout_ms: int = Field(default=30_000, gt=0)
    pg_idle_in_transaction_timeout_ms: int = Field(default=60_000, gt=0)

    cache_url: SecretStr | None = None
    cache_enabled: bool = True  # False: the tenant cache (horizon.core.cache) loads every value from its source
    # API rate limits (horizon.core.http.rate_limits, 09-api-design §3.7): requests a minute per user, per API
    # key and per tenant (its users and keys together).
    rate_limit_user_per_minute: int = Field(default=600, gt=0)
    rate_limit_key_per_minute: int = Field(default=1_200, gt=0)
    rate_limit_tenant_per_minute: int = Field(default=6_000, gt=0)
    # OIDC access tokens (08 §2). None: no token is accepted, so every /v1 route answers 401.
    oidc_issuer: str | None = None
    oidc_audience: str = "horizon-api"
    oidc_jwks_url: str | None = None  # None: from the issuer's discovery document
    # Tokens of platform admins, for the internal admin console only (horizon_console, ADR-0031): a realm of its own,
    # never the customers'. None: the console accepts no token.
    platform_oidc_issuer: str | None = None
    platform_oidc_audience: str = "horizon-console"
    platform_oidc_client_id: str = "horizon-console-web"  # the one client whose tokens the console accepts
    platform_oidc_jwks_url: str | None = None  # None: from the issuer's discovery document
    # Tenant provisioning's client of the realm (08 §2). Read by the operator job (horizon.entrypoints.admin) and the
    # provisioner, never by api or worker pods. None: no tenant can be created.
    keycloak_provisioner_client_id: str = "horizon-provisioner"
    keycloak_provisioner_secret: SecretStr | None = None
    # The identity worker's client of the realm (ADR-0023): its service account manages users and their memberships.
    # Read by the worker of the queue `horizon-identity` only; every other runtime refuses to start with it.
    keycloak_members_client_id: str = "horizon-members"
    keycloak_members_secret: SecretStr | None = None
    # Tokens of suppliers' people, for the supplier portal only (horizon_portal, ADR-0036): a realm of their own. None:
    # the portal accepts no token.
    supplier_oidc_issuer: str | None = None
    supplier_oidc_audience: str = "horizon-portal"
    supplier_oidc_client_id: str = "horizon-portal-web"  # the one client whose tokens the portal accepts
    supplier_oidc_jwks_url: str | None = None  # None: from the issuer's discovery document
    # The identity worker's client of that realm: it makes, mails and deletes accounts there and nowhere else. The
    # operator job that erases a tenant uses it too. None: nobody of a supplier can be invited.
    keycloak_supplier_accounts_client_id: str = "horizon-supplier-accounts"
    keycloak_supplier_accounts_secret: SecretStr | None = None
    portal_url: str | None = None  # where that realm's invitation leads: a redirect URI of `horizon-portal-web`
    # Where an invitation's link leads once the password is set: a redirect URI of the realm's `horizon-web`.
    # None: Keycloak's own page ends it. The links of notification mail start with it too.
    web_url: str | None = None
    # The mail server of the notifications worker, the only runtime that sends mail or holds the password. Keycloak
    # reads variables of the same names for its own mail. None: not configured.
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_from: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+$")
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = False
    smtp_ssl: bool = False  # TLS from the first byte (port 465)
    # The development identity (horizon.core.http.dev_identity): the caller of every request without a token,
    # for the local web app until Keycloak. Only with `HORIZON_ENVIRONMENT=local`; anywhere else, no start.
    dev_tenant: UUID | None = None
    dev_roles: str = "planning-admin"  # comma-separated client roles (08 §3)

    s3_bucket: str | None = None
    audit_bucket: str | None = None  # where the job that erases a tenant locks its certificate
    s3_endpoint: str | None = None  # None: the provider's default endpoint
    s3_region: str = "us-east-1"
    s3_access_key: SecretStr | None = None  # None: the workload identity of the pod
    s3_secret_key: SecretStr | None = None
    # Object tags carry each object's data class for the lifecycle rules. None: on, except on OCI's endpoint,
    # whose S3 API has no object tags and whose lifecycle matches name patterns instead.
    s3_object_tags: bool | None = None
    # Connections of the process's one client. The worker runs up to worker_max_concurrent_activities at once.
    s3_max_connections: int = Field(default=64, gt=0, le=1_000)

    # Where a worker keeps the pretrained models' weights it downloaded (horizon.core.model_weights), in a private
    # directory of its user id inside it. None: `horizon-models` in the system's temporary directory. Every file is
    # checked before use.
    model_cache_dir: Path | None = None
    # The files of the sample data of a trial tenant (`python -m horizon.synthetic --profile sample`, its `canonical/`
    # directory), which the ingest worker copies to the tenant's lake prefix. The worker's image sets it.
    sample_data_dir: Path | None = None
    # Whether every forecast run has the pretrained models, and the compute worker waits for their weights before it
    # takes work. None: on, except in the local environments, whose lake has none until a developer publishes them.
    pretrained_models: bool | None = None
    # The definitions of the semantic layer (packages/semantic-model), which the API reads once, when it starts. None:
    # those of the checkout. The API's image sets it.
    semantic_model_dir: Path | None = None
    # How long a sealed audit day's digest stays locked. None: as long as the audit log keeps the day's month
    # (02-data-platform §6). Only the local environments shorten it.
    audit_lock_days: int | None = Field(default=None, gt=0)

    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # OTLP/HTTP base URL; signals go to /v1/traces, /v1/metrics and /v1/logs. None: export nothing.
    otlp_endpoint: str | None = None

    # ClickHouse, the serving store (horizon.core.clickhouse). None: not configured, and runs publish without
    # projections. Tenant users' passwords are derived by the key service under `ch_key`; the administrator's
    # credentials are for migrations and provisioning only.
    ch_url: str | None = None
    ch_database: str = Field(default="horizon", pattern=r"^[a-z][a-z0-9_]{0,62}$")
    # The cluster whose nodes replicate the tables (`remote_servers`); None: one node, single-node tables.
    ch_cluster: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,62}$")
    ch_key: str | None = None
    ch_password_version: int = Field(default=1, ge=1)
    ch_admin_user: str | None = None
    ch_admin_password: SecretStr | None = None
    # The password of `<database>_provisioner`, which makes tenants' users and is not the administrator (ADR-0031). Read
    # by the provisioner, and by the migration job, which makes that user. It is not derived under `ch_key`, as tenants'
    # are: every runtime with that key could then sign in as it.
    ch_provisioner_password: SecretStr | None = None
    ch_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    ch_max_connections: int = Field(default=32, gt=0, le=1_000)
    # New rows of the grid's tables go to those ordered by code (02-data-platform §4.3). Off only while a cell that has
    # plans gets the first version that reads them.
    series_by_code: bool = True

    # Envelope encryption (horizon.core.platform.key_service). None: not configured.
    key_service: KeyServiceName | None = None
    local_key: SecretStr | None = None  # base64 of 32 bytes; `local` key service only
    kms_region: str | None = None  # None: the region of the pod's environment
    # The MAC key of signed tenant grants (horizon.core.grants): a KMS HMAC_256 key's alias or ARN on AWS.
    # None: not configured, and no tenant workflow starts or runs.
    grant_key: str | None = None
    # The key that signs the job plans of Bridge Agents (#507): an ECC_NIST_P256 KMS key's alias or ARN on AWS. Only the
    # API has it, and the gateway refuses to start with it. None: not configured, and no source mapping is approved.
    plan_key: str | None = None
    # Each tenant's key, which wraps the data keys of its workflow payloads (horizon.core.workflows.codec) and, with
    # `aws-kms`, encrypts its objects in the lake (horizon.core.platform.object_storage):
    # `{tenant_id}` is replaced by the tenant's id, e.g. `alias/horizon-dev-tenant-{tenant_id}` on AWS.
    # None: not configured, and no client of Temporal connects (payloads are never sent in plaintext).
    tenant_key_pattern: str | None = None
    # The KMS policy of each tenant's key, JSON with `{tenant_id}` (Terraform's `tenant_key_policy`). Read by the
    # operator job (`admin create-tenant`) and the provisioner, which create the keys. `aws-kms` only.
    tenant_key_policy: str | None = None

    limits_series_per_run: int | None = Field(default=None, gt=0)
    limits_run_concurrency: int | None = Field(default=None, gt=0)
    limits_tenants: int | None = Field(default=None, gt=0)
    limits_upload_mb: int | None = Field(default=None, gt=0)

    # Temporal (horizon.core.temporal). No address: not configured. Certificate and key (PEM) only for mTLS,
    # as Temporal Cloud needs; they usually come as files from the secrets directory.
    temporal_address: str | None = None
    temporal_namespace: str | None = None
    temporal_tls_cert: SecretStr | None = None
    temporal_tls_key: SecretStr | None = None
    worker_shutdown_seconds: float = Field(default=30.0, gt=0, le=600)  # running activities get this long
    # Work one worker process runs at once; sized to the pod's CPU and memory, and scaled out with more pods.
    worker_max_concurrent_activities: int = Field(default=100, gt=0, le=10_000)
    worker_max_concurrent_workflow_tasks: int = Field(default=100, gt=0, le=10_000)

    # The ingestion gateway (horizon_gateway, ADR-0014). The agent CA's certificates (PEM): None accepts no agent.
    # The edge verifies each agent's client certificate and forwards it, URL-encoded, in the named header.
    gateway_agent_ca: str | None = None
    # The agent CA's private key (PEM), a secret of the gateway only: it signs agents' certificates at enrolment
    # and rotation (ADR-0022). None: the gateway enrols and rotates nothing.
    gateway_agent_ca_key: SecretStr | None = None
    gateway_enrolments_per_minute: int = Field(default=10, gt=0, le=10_000)  # per source address, per process
    gateway_client_cert_header: str = Field(default="ssl-client-cert", pattern=r"^[a-z0-9-]{1,64}$")
    # Per tenant: uploads waiting for their file or still staging, and declared upload bytes a UTC day.
    gateway_open_uploads: int = Field(default=4, gt=0, le=1_000)
    gateway_daily_upload_bytes: int = Field(default=20 * 1024**3, gt=0)
    gateway_agent_requests_per_minute: int = Field(default=120, gt=0, le=60_000)  # per agent, per gateway process
    gateway_max_in_flight: int = Field(default=32, gt=0, le=10_000)  # requests one process serves at once

    @model_validator(mode="before")
    @classmethod
    def _local_defaults(cls, data: Any) -> Any:
        if isinstance(data, dict):
            environment = str(data.get("environment", "local"))
            if environment in LOCAL_ENVIRONMENTS:
                defaults = dict(_LOCAL_DEFAULTS)
                if environment == "local":
                    defaults.update(_LOCAL_ONLY_DEFAULTS)
                role = _local_database_role.get()
                defaults |= {"pg_user": role, "pg_password": local_password(role)}
                if role in (ADMIN, OFFBOARD):  # the job that erases a tenant deletes as the administrator
                    defaults |= {
                        "ch_admin_user": LOCAL_CLICKHOUSE_ADMIN[0],
                        "ch_admin_password": LOCAL_CLICKHOUSE_ADMIN[1],
                    }
                lake_user = _local_lake_user.get()
                lake = local_lake_credentials(role) if lake_user is None else local_lake_user_credentials(lake_user)
                if lake is not None:
                    defaults |= {"s3_access_key": lake[0], "s3_secret_key": lake[1]}
                if role == OFFBOARD:
                    defaults["audit_bucket"] = LOCAL_AUDIT_BUCKET
                if role == AUDITOR:
                    defaults["s3_bucket"] = LOCAL_AUDIT_BUCKET
                if data.get("temporal_address") is not None:
                    del defaults["temporal_namespace"]  # another server: its namespace must be named, never `default`
                return {**defaults, **data}
        return data

    @field_validator("otlp_endpoint", mode="before")
    @classmethod
    def _otlp_endpoint_is_an_http_url(cls, value: Any) -> Any:
        if value == "":
            return None  # set but empty: telemetry export is off
        if isinstance(value, str) and not value.startswith(("http://", "https://")):
            raise ValueError("must be an http:// or https:// URL")
        return value

    @field_validator(*_WEB_ADDRESSES)
    @classmethod
    def _oidc_urls(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("must be an http:// or https:// URL")
        return value.rstrip("/") if value is not None else None

    @model_validator(mode="after")
    def _oidc_over_tls(self) -> Settings:
        for name in _WEB_ADDRESSES:
            value = getattr(self, name)
            if value is not None and not self.is_local and not value.startswith("https://"):
                raise ValueError(f"{ENV_PREFIX}{name.upper()} must be https:// outside the local environments")
        return self

    @model_validator(mode="after")
    def _smtp_complete(self) -> Settings:
        if (self.smtp_user is None) != (self.smtp_password is None):
            raise ValueError(f"set both {ENV_PREFIX}SMTP_USER and {ENV_PREFIX}SMTP_PASSWORD, or neither")
        if self.smtp_ssl and self.smtp_starttls:
            raise ValueError(f"set {ENV_PREFIX}SMTP_SSL or {ENV_PREFIX}SMTP_STARTTLS, not both")
        if self.smtp_host is not None and not self.is_local and not (self.smtp_ssl or self.smtp_starttls):
            raise ValueError(
                f"outside the local environments mail goes over TLS; set {ENV_PREFIX}SMTP_STARTTLS or _SSL"
            )
        return self

    @field_validator("tenant_key_pattern")
    @classmethod
    def _pattern_names_the_tenant(cls, value: str | None) -> str | None:
        if value is not None and (value.count("{tenant_id}") != 1 or "{" in value.replace("{tenant_id}", "")):
            raise ValueError("must name {tenant_id} once and nothing else in braces")
        return value

    @field_validator("tenant_key_policy")
    @classmethod
    def _policy_is_a_template(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                document = json.loads(value)
            except ValueError:
                raise ValueError("must be JSON") from None
            if not isinstance(document, dict) or "Statement" not in document or "{tenant_id}" not in value:
                raise ValueError("must be a key policy that names {tenant_id}")
        return value

    @field_validator("local_key")
    @classmethod
    def _local_key_is_32_bytes(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            try:
                decoded = base64.b64decode(value.get_secret_value(), validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("must be base64") from None
            if len(decoded) != 32:
                raise ValueError("must be the base64 of 32 bytes")
        return value

    @model_validator(mode="after")
    def _temporal_complete(self) -> Settings:
        if (self.temporal_tls_cert is None) != (self.temporal_tls_key is None):
            raise ValueError(f"set both {ENV_PREFIX}TEMPORAL_TLS_CERT and {ENV_PREFIX}TEMPORAL_TLS_KEY, or neither")
        if self.temporal_address is not None and self.temporal_namespace is None:
            raise ValueError(f"{ENV_PREFIX}TEMPORAL_ADDRESS needs {ENV_PREFIX}TEMPORAL_NAMESPACE")
        if self.temporal_address is not None and self.environment in _TEMPORAL_CLOUD and self.temporal_tls_cert is None:
            raise ValueError(
                f"{self.environment} reaches Temporal Cloud over mTLS; set {ENV_PREFIX}TEMPORAL_TLS_CERT and _KEY"
            )
        return self

    @model_validator(mode="after")
    def _key_service_fits_the_environment(self) -> Settings:
        if self.key_service == "local":
            if not self.is_local:
                raise ValueError(f"{ENV_PREFIX}KEY_SERVICE=local is only for the local environments")
            if self.local_key is None:
                raise ValueError(f"{ENV_PREFIX}KEY_SERVICE=local needs {ENV_PREFIX}LOCAL_KEY")
        return self

    @model_validator(mode="after")
    def _agent_ca_complete(self) -> Settings:
        if self.gateway_agent_ca_key is not None and self.gateway_agent_ca is None:
            raise ValueError(f"{ENV_PREFIX}GATEWAY_AGENT_CA_KEY needs {ENV_PREFIX}GATEWAY_AGENT_CA")
        return self

    @model_validator(mode="after")
    def _clickhouse_complete(self) -> Settings:
        if self.ch_url is None:
            return self
        if self.ch_key is None or self.key_service is None:
            raise ValueError(
                f"ClickHouse is partly configured; also set {ENV_PREFIX}CH_KEY and {ENV_PREFIX}KEY_SERVICE"
            )
        if not self.is_local and not self.ch_url.startswith("https://"):
            raise ValueError(f"{ENV_PREFIX}CH_URL must be https:// outside the local environments")
        return self

    @model_validator(mode="after")
    def _dev_identity_only_in_local(self) -> Settings:
        if self.dev_tenant is None:
            return self
        if self.environment != "local":
            raise ValueError(f"{ENV_PREFIX}DEV_TENANT is for HORIZON_ENVIRONMENT=local only")
        unknown = set(self.dev_role_set) - ROLES
        if not self.dev_role_set or unknown:
            raise ValueError(f"{ENV_PREFIX}DEV_ROLES names roles that do not exist: {sorted(unknown)}")
        return self

    @property
    def dev_role_set(self) -> frozenset[str]:
        return frozenset(role.strip() for role in self.dev_roles.split(",") if role.strip())

    @model_validator(mode="after")
    def _platform_admins_have_their_own_realm(self) -> Settings:
        if self.platform_oidc_issuer is not None and self.platform_oidc_issuer == self.oidc_issuer:
            raise ValueError(f"{ENV_PREFIX}PLATFORM_OIDC_ISSUER is the customers' issuer; it needs a realm of its own")
        return self

    @model_validator(mode="after")
    def _suppliers_have_their_own_realm(self) -> Settings:
        issuer = self.supplier_oidc_issuer
        if issuer is not None and issuer in (self.oidc_issuer, self.platform_oidc_issuer):
            raise ValueError(f"{ENV_PREFIX}SUPPLIER_OIDC_ISSUER is another realm's; suppliers need one of their own")
        return self

    @model_validator(mode="after")
    def _database_all_or_nothing(self) -> Settings:
        database = {"pg_host": self.pg_host, "pg_user": self.pg_user, "pg_password": self.pg_password}
        missing = [name for name, value in database.items() if value is None]
        if 0 < len(missing) < len(database):
            names = ", ".join(f"{ENV_PREFIX}{name.upper()}" for name in missing)
            raise ValueError(f"the database is partly configured; also set {names}")
        return self

    @property
    def is_local(self) -> bool:
        return self.environment in LOCAL_ENVIRONMENTS

    @property
    def runs_pretrained_models(self) -> bool:
        return not self.is_local if self.pretrained_models is None else self.pretrained_models

    @property
    def database_configured(self) -> bool:
        return self.pg_host is not None

    @property
    def cache_configured(self) -> bool:
        return self.cache_url is not None

    @property
    def object_tags(self) -> bool:
        if self.s3_object_tags is not None:
            return self.s3_object_tags
        return not self._oci_object_storage

    @property
    def object_retention(self) -> bool:
        """Whether the store takes Object Lock retention per object. OCI's S3 API does not: an OCI bucket locks
        its objects with a retention rule instead (infra/terraform/modules/oci-compact-environment)."""
        return not self._oci_object_storage

    @property
    def lake_key_pattern(self) -> str | None:
        """The name of the KMS key that encrypts each tenant's objects: the tenant's own. None where tenants have no
        key at the object store, which then encrypts as the bucket does by default (13-hosting-substrates §3)."""
        return self.tenant_key_pattern if self.key_service == "aws-kms" else None

    @property
    def _oci_object_storage(self) -> bool:
        return (urlsplit(self.s3_endpoint or "").hostname or "").endswith(".oraclecloud.com")

    @property
    def object_storage_configured(self) -> bool:
        return self.s3_bucket is not None

    @property
    def clickhouse_configured(self) -> bool:
        """ClickHouse and the key that derives tenant passwords: the runtimes can reach tenant identities."""
        return self.ch_url is not None and self.ch_key is not None and self.key_service is not None

    @property
    def mail_configured(self) -> bool:
        """The mail server, the sender and the web app that the mail links to."""
        return self.smtp_host is not None and self.smtp_from is not None and self.web_url is not None

    @property
    def temporal_configured(self) -> bool:
        return self.temporal_address is not None

    @property
    def local_key_bytes(self) -> bytes:
        assert self.local_key is not None, "only called when the local key service is configured"
        return base64.b64decode(self.local_key.get_secret_value())

    @property
    def limits(self) -> Limits:
        """The workload caps. Raises `SettingsError` naming every unset cap (deployed environments only)."""
        missing = [name for name in _LIMITS if getattr(self, name) is None]
        if missing:
            names = ", ".join(f"{ENV_PREFIX}{name.upper()}" for name in missing)
            raise SettingsError(f"invalid configuration: set every workload limit; missing {names}")
        return Limits(*(getattr(self, name) for name in _LIMITS))


def load_settings(*, local_database_role: str = API, local_lake_user: str | None = None) -> Settings:
    """Read and validate the settings from the environment, or raise `SettingsError`.

    `local_database_role` is the PostgreSQL role (`horizon.core.db_roles`) whose local credentials fill in
    `pg_user` and `pg_password` in the local environments: each process connects as its own role. Deployed,
    each pod gets its role's credentials from its own secret, and this has no effect.

    `local_lake_user` replaces the role's lake user in the local environments, for a process whose lake identity
    is not its database role's (`LOCAL_BENCHMARK_LAKE_USER`). Deployed, `HORIZON_S3_*` name the identity.
    """
    if local_database_role not in LOCAL_DATABASE_ROLES:
        raise ValueError(f"unknown database role {local_database_role!r}")
    if local_lake_user is not None and local_lake_user != LOCAL_BENCHMARK_LAKE_USER:
        raise ValueError(f"unknown lake user {local_lake_user!r}")
    role_token = _local_database_role.set(local_database_role)
    user_token = _local_lake_user.set(local_lake_user)
    try:
        return _load()
    finally:
        _local_lake_user.reset(user_token)
        _local_database_role.reset(role_token)


def _load() -> Settings:
    secrets_dir = os.environ.get(SECRETS_DIR_VARIABLE)
    if secrets_dir is not None and not Path(secrets_dir).is_dir():
        raise SettingsError(f"invalid configuration: {SECRETS_DIR_VARIABLE} is not a directory")
    try:
        return Settings(_secrets_dir=secrets_dir)
    except ValidationError as exc:
        problems = "; ".join(
            f"{ENV_PREFIX}{'_'.join(str(part) for part in error['loc']).upper() or 'SETTINGS'}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise SettingsError(f"invalid configuration: {problems}") from None


def refuse_job_credentials(
    settings: Settings, *, manages_members: bool = False, sends_mail: bool = False, creates_tenants: bool = False
) -> None:
    """Refuse a runtime (api, gateway, worker) that holds a secret that is not its own, outside the local
    environments. Tenant provisioning's service account manages every organization, and an organization's
    `tenant_id` is what the API binds a request to, so only the operator job (horizon.entrypoints.admin) and the
    provisioner (`creates_tenants`, ADR-0031) hold it (08 §2). The members client's reaches every user, so of these only
    the identity worker holds it (`manages_members`, ADR-0023). The mail server's password is the notifications worker's
    (`sends_mail`). The policy of tenant keys is only for what creates them (08 §6)."""
    if settings.is_local:
        return
    if settings.keycloak_members_secret is not None and not manages_members:
        raise SettingsError(
            "the members client's secret (HORIZON_KEYCLOAK_MEMBERS_SECRET) is for the identity worker only"
        )
    if settings.keycloak_supplier_accounts_secret is not None and not manages_members:
        raise SettingsError(
            "the suppliers' accounts client's secret (HORIZON_KEYCLOAK_SUPPLIER_ACCOUNTS_SECRET) is for the identity "
            "worker only"
        )
    if settings.smtp_password is not None and not sends_mail:
        raise SettingsError("the mail server's password (HORIZON_SMTP_PASSWORD) is for the notifications worker only")
    if creates_tenants:
        return
    if settings.keycloak_provisioner_secret is not None:
        raise SettingsError(
            "tenant provisioning's secret (HORIZON_KEYCLOAK_PROVISIONER_SECRET) is for jobs and the provisioner only"
        )
    if settings.ch_provisioner_password is not None:
        raise SettingsError(
            "ClickHouse's user that makes tenants' users (HORIZON_CH_PROVISIONER_PASSWORD) is for the provisioner only"
        )
    if settings.tenant_key_policy is not None:
        raise SettingsError("creating tenant keys (HORIZON_TENANT_KEY_POLICY) is for jobs and the provisioner only")


def require_lake_keys(settings: Settings) -> None:
    """Refuse a runtime that would write tenants' objects without the tenant's key, where tenants have one."""
    if settings.key_service == "aws-kms" and settings.object_storage_configured and settings.tenant_key_pattern is None:
        raise SettingsError("each tenant's objects are encrypted under its key; set HORIZON_TENANT_KEY_PATTERN")
