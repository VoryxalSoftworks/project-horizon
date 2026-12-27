"""Bridge Agents and the quotas of what they send (issue #103, 03-integrations §3, ADR-0014).

Pure: no I/O. An agent is a program a tenant runs inside its own network. It is known by the SHA-256 of its
current client certificate, which enrolment records and rotation replaces: a request is the agent's only while its
certificate is that one (or the one a rotation signed next) and the agent is active. The record is therefore the
revocation list.

Enrolment (#34, ADR-0022): a tenant admin creates a pending agent and gets a one-time code, `<tenant id>.<secret>`,
valid for `ENROLMENT_TTL`. Only the secret's SHA-256 is stored. The agent sends the code with a certificate signing
request; the gateway signs a certificate for the agent's id and the agent becomes active, once. Rotation signs the
next certificate (`CERTIFICATE_LIFETIME`); the agent's first request with it makes it current.

Quotas bound what one tenant's agents may ask of the gateway at once, so one tenant cannot fill the ingestion
queue for the others. They count the tenant's uploads and batches, whoever made them.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from horizon.core.errors import RetryLater
from horizon.modules.ingestion.domain.errors import IngestionError

SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_NAME = 128
MAX_VERSION = 64
SEEN_EVERY = timedelta(minutes=1)  # `last_seen_at` is written at most this often: a heartbeat is not a write
BUSY_RETRY = timedelta(minutes=1)  # when to ask again after the open-uploads quota
ENROLMENT_TTL = timedelta(hours=24)  # how long a one-time enrolment code works
CERTIFICATE_LIFETIME = timedelta(days=30)  # an agent rotates its certificate well before it ends
SECRET = re.compile(r"[a-z2-7]{32}")  # 160 random bits, base32
_CODE = re.compile(
    r"(?P<tenant>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.(?P<secret>[a-z2-7]{32})"
    # The agent's id and the fingerprint of the plan key (#507) are for the agent, which keeps them. An agent of before
    # that sends the whole code here.
    r"(?:\.[0-9a-f]{32}\.[a-z2-7]{52})?"
)


class AgentStatus(StrEnum):
    PENDING = "pending"  # created by a tenant admin; its enrolment code is not used yet
    ACTIVE = "active"
    REVOKED = "revoked"  # its certificate no longer acts for the tenant, whatever its dates say


@dataclass(frozen=True, slots=True)
class Agent:
    id: UUID
    name: str
    certificate_sha256: str | None  # None while pending
    status: AgentStatus
    version: str | None
    created_at: datetime
    last_seen_at: datetime | None
    certificate_expires_at: datetime | None = None
    next_certificate_sha256: str | None = None  # signed by a rotation, not used yet

    def accepts(self, certificate_sha256: str) -> bool:
        """The certificate acts for this agent: the agent is active and the certificate is its current one, or
        the one its last rotation signed."""
        return self.status is AgentStatus.ACTIVE and certificate_sha256 in (
            self.certificate_sha256,
            self.next_certificate_sha256,
        )

    def switches_to(self, certificate_sha256: str) -> bool:
        """The request uses the rotated certificate for the first time: it becomes the current one."""
        return self.next_certificate_sha256 is not None and certificate_sha256 == self.next_certificate_sha256

    def seen_due(self, now: datetime) -> bool:
        return self.last_seen_at is None or now - self.last_seen_at >= SEEN_EVERY


@dataclass(frozen=True, slots=True)
class AgentInfo:
    """An agent as its tenant sees it: never a certificate's hash or an enrolment code's."""

    id: UUID
    name: str
    status: AgentStatus
    version: str | None
    last_seen_at: datetime | None
    certificate_expires_at: datetime | None  # of the current certificate; None while pending


@dataclass(frozen=True, slots=True)
class EnrolmentCode:
    """A one-time enrolment code: the tenant it enrols into and a random secret. The text form is what a tenant
    admin copies to the agent; only `secret_sha256` is stored."""

    tenant_id: UUID
    secret: str

    def __post_init__(self) -> None:
        if not SECRET.fullmatch(self.secret):
            raise ValueError("an enrolment secret is 32 base32 characters")

    def __str__(self) -> str:
        return f"{self.tenant_id}.{self.secret}"

    def __repr__(self) -> str:
        return f"EnrolmentCode(tenant_id={self.tenant_id!r}, secret=...)"  # never print the secret

    @property
    def secret_sha256(self) -> str:
        return hashlib.sha256(self.secret.encode()).hexdigest()

    @classmethod
    def parse(cls, text: str) -> EnrolmentCode:
        """Raises `AgentRefused` for anything that is not a code: a malformed code is refused like a wrong one."""
        match = _CODE.fullmatch(text.strip())
        if match is None:
            raise AgentRefused("not an enrolment code")
        return cls(UUID(match["tenant"]), match["secret"])


@dataclass(frozen=True, slots=True)
class NewAgent:
    """What creating an agent returns, once: the code is not stored and cannot be read again."""

    agent: Agent
    code: EnrolmentCode
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class IssuedCertificate:
    """A certificate the gateway signed for an agent: the PEM chain (leaf first), the leaf's SHA-256 and its end."""

    chain_pem: str
    sha256: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class AgentQuotas:
    """Per tenant. `open_uploads`: uploads waiting for their file plus batches still staging. `daily_bytes`:
    declared sizes of the uploads asked for since 00:00 UTC."""

    open_uploads: int
    daily_bytes: int

    def __post_init__(self) -> None:
        if self.open_uploads < 1 or self.daily_bytes < 1:
            raise ValueError("a quota is at least 1")


@dataclass(frozen=True, slots=True)
class Usage:
    open_uploads: int
    bytes_today: int


def check_quotas(quotas: AgentQuotas, usage: Usage, size: int, now: datetime) -> None:
    """Raise `QuotaExceeded` when an upload of `size` bytes would pass a quota; it then records nothing."""
    check_open_uploads(quotas, usage)
    if usage.bytes_today + size > quotas.daily_bytes:
        raise QuotaExceeded("daily_bytes", retry_after=seconds_to_midnight(now))


def check_open_uploads(quotas: AgentQuotas, usage: Usage) -> None:
    """Raise `QuotaExceeded` when the tenant may not have one more open upload."""
    if usage.open_uploads >= quotas.open_uploads:
        raise QuotaExceeded("open_uploads", retry_after=int(BUSY_RETRY.total_seconds()))


def seconds_to_midnight(now: datetime) -> int:
    """Seconds until the next 00:00 UTC, when the daily quota starts again."""
    now = now.astimezone(UTC)
    midnight = datetime(now.year, now.month, now.day, tzinfo=UTC) + timedelta(days=1)
    return max(1, int((midnight - now).total_seconds()))


def check_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= MAX_NAME:
        raise InvalidAgent(f"an agent's name has 1 to {MAX_NAME} characters")
    return name


def check_fingerprint(certificate_sha256: str) -> str:
    if not SHA256.fullmatch(certificate_sha256):
        raise InvalidAgent("a certificate fingerprint is 64 lowercase hex characters")
    return certificate_sha256


class InvalidAgent(IngestionError):
    code = "invalid_agent"
    status = 422
    title = "Invalid agent"


class AgentNotFound(IngestionError):
    code = "agent_not_found"
    status = 404
    title = "Agent not found"


class AgentRefused(IngestionError):
    """The certificate acts for no active agent of its tenant. One error for every case, on purpose: a refusal
    does not say whether the agent exists, was revoked or has another certificate."""

    code = "agent_refused"
    status = 401
    title = "Agent not recognised"


class QuotaExceeded(RetryLater, IngestionError):
    """The tenant's agents asked for more than a quota allows. Nothing was recorded; ask again after
    `Retry-After`. The message names the quota."""

    code = "quota_exceeded"
    status = 429
    title = "Ingestion quota exceeded"

    def __init__(self, quota: str, *, retry_after: int) -> None:
        super().__init__(f"the tenant's {quota} quota is used up", retry_after=retry_after)
        self.quota = quota
