"""An agent's identity from its client certificate: the gateway's place to make a tenant context (08 §4.1).

mTLS ends at the gateway's edge, which verifies the client certificate against the agent CA trust store and
forwards it, URL-encoded PEM (the leaf, then any intermediates), in one header (`gateway_client_cert_header`).
Here, on every request:

1. The forwarded chain is verified again against the agent CA: signatures, validity dates, CA constraints and the
   client-auth key usage (`cryptography`'s client verifier).
2. The certificate's one `urn:horizon:agent:<tenant_id>:<agent_id>` URI SAN names the tenant and the agent.
   Enrolment (#34) signs it; nothing in the request can set or change it.
3. The tenant context comes from that tenant. Inside it, the agent's record must be active and name this
   certificate's SHA-256 (`ingestion.authenticate_agent`): a revoked agent, or a certificate rotation replaced,
   acts for nobody.

Enrolment (#34, ADR-0021) is the one request without a certificate: `enrolment_context` makes the context of the
tenant a one-time code names. Nothing is trusted from it yet: the code's secret must match a pending agent of that
tenant, under RLS, before the gateway signs anything (`ingestion.enrol_agent`).

Every refusal is the same `agent_refused` (401). **Trust boundary:** a certificate is not a secret, so a request
that reached the gateway without passing the edge could carry someone else's. Only the edge may reach the
gateway (its NetworkPolicy), and the edge replaces any header of that name that a client sends.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import unquote
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

from horizon.core.tenancy import TenantContext
from horizon.modules.ingestion.api import AgentRefused, EnrolmentCode

MAX_HEADER = 16_384  # a leaf and two intermediates, URL-encoded, with room to spare
_SUBJECT = re.compile(
    r"urn:horizon:agent:(?P<tenant>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r":(?P<agent>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)


def agent_uri(tenant_id: UUID, agent_id: UUID) -> str:
    """The URI SAN an agent's certificate carries (enrolment, #34, signs it)."""
    return f"urn:horizon:agent:{tenant_id}:{agent_id}"


def enrolment_context(code: EnrolmentCode) -> TenantContext:
    """The tenant an enrolment code names, to look the code up in, under RLS. Not proof of anything by itself."""
    return TenantContext(code.tenant_id)


@dataclass(frozen=True, slots=True)
class AgentCertificate:
    tenant_id: UUID
    agent_id: UUID
    sha256: str  # of the leaf certificate's DER: the agent record names its current one


class AgentCertificates:
    """Verifies forwarded agent certificates against the agent CA. Built once per process."""

    def __init__(self, ca_pem: str) -> None:
        try:
            roots = x509.load_pem_x509_certificates(ca_pem.encode())
        except ValueError:
            roots = []
        if not roots:
            raise ValueError("the agent CA bundle holds no certificate")
        self._store = Store(roots)

    def verify(self, forwarded: str | None, *, now: datetime | None = None) -> AgentCertificate:
        """The agent a forwarded certificate names. Raises `AgentRefused` for anything else."""
        if not forwarded or len(forwarded) > MAX_HEADER:
            raise AgentRefused("no agent certificate")
        try:
            chain = x509.load_pem_x509_certificates(unquote(forwarded).encode())
        except ValueError:
            raise AgentRefused("the agent certificate is not readable") from None
        leaf, intermediates = chain[0], chain[1:]
        verifier = PolicyBuilder().store(self._store).time(now or datetime.now(UTC)).build_client_verifier()
        try:
            verified = verifier.verify(leaf, intermediates)
        except VerificationError:
            raise AgentRefused("the agent certificate is not trusted") from None
        names = [
            match
            for name in verified.subjects or ()
            if isinstance(name, x509.UniformResourceIdentifier) and (match := _SUBJECT.fullmatch(name.value))
        ]
        if len(names) != 1:
            raise AgentRefused("the agent certificate names no single agent")
        return AgentCertificate(
            tenant_id=UUID(names[0]["tenant"]),
            agent_id=UUID(names[0]["agent"]),
            sha256=leaf.fingerprint(hashes.SHA256()).hex(),
        )
