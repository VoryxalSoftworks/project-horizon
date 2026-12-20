"""The agent CA: signs Bridge Agents' client certificates at enrolment and rotation (issue #34, ADR-0021).

The gateway holds the CA's private key (`gateway_agent_ca_key`, a secret only it is given). It signs only what a
verified request entitles: at enrolment, a pending agent whose one-time code matched; at rotation, the agent of the
verified current certificate. A certificate acts for nobody until the agent's record names its SHA-256, which the
gateway's own database role writes in the same transaction.

What the agent sends is a certificate signing request (CSR). Of it, only the public key is used, and only an ECDSA
P-256 key whose CSR signature is valid: the agent proves it holds the private key, which never leaves it. The
subject, the `urn:horizon:agent:<tenant>:<agent>` URI SAN, the client-auth usage and the 30-day validity are
the gateway's, whatever the CSR asks for.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from horizon.core.errors import HorizonError
from horizon.modules.ingestion.api import IssuedCertificate
from horizon_gateway.identity import agent_uri

MAX_CSR = 4_096  # an ECDSA P-256 CSR in PEM is about 500 characters
LIFETIME = timedelta(days=30)
BACKDATE = timedelta(minutes=5)  # an agent's clock a little behind still accepts the certificate


class InvalidCertificateRequest(HorizonError):
    code = "invalid_csr"
    status = 422
    title = "Invalid certificate signing request"


def check_request(csr_pem: str) -> x509.CertificateSigningRequest:
    """A CSR the gateway signs: readable, self-signed by its key, and that key ECDSA P-256. Raises
    `InvalidCertificateRequest` otherwise."""
    if not csr_pem or len(csr_pem) > MAX_CSR:
        raise InvalidCertificateRequest(f"a certificate signing request is a PEM of at most {MAX_CSR} characters")
    try:
        csr = x509.load_pem_x509_csr(csr_pem.encode())
    except ValueError:
        raise InvalidCertificateRequest("the certificate signing request is not readable") from None
    if not csr.is_signature_valid:
        raise InvalidCertificateRequest("the certificate signing request's signature is not valid")
    key = csr.public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise InvalidCertificateRequest("the agent's key is ECDSA P-256")
    return csr


class AgentAuthority:
    """Signs agent certificates with the agent CA. Built once per process from the CA's certificate and key."""

    def __init__(self, ca_pem: str, key_pem: str) -> None:
        key = serialization.load_pem_private_key(key_pem.encode(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey):
            raise ValueError("the agent CA key is ECDSA or RSA")
        public = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        matching = [
            certificate
            for certificate in x509.load_pem_x509_certificates(ca_pem.encode())
            if certificate.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            == public
        ]
        if not matching:
            raise ValueError("no certificate of the agent CA bundle has the agent CA key")
        self._key = key
        self._certificate = matching[0]

    def issue(
        self, csr: x509.CertificateSigningRequest, tenant_id: UUID, agent_id: UUID, *, now: datetime | None = None
    ) -> IssuedCertificate:
        """A client certificate for the agent, with the CSR's key, valid `LIFETIME` (never past the CA's end)."""
        now = (now or datetime.now(UTC)).replace(microsecond=0)
        not_after = min(now + LIFETIME, self._certificate.not_valid_after_utc)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Horizon agent {agent_id}")]))
            .issuer_name(self._certificate.subject)
            .public_key(csr.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - BACKDATE)
            .not_valid_after(not_after)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .add_extension(
                x509.SubjectAlternativeName([x509.UniformResourceIdentifier(agent_uri(tenant_id, agent_id))]),
                critical=False,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(csr.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()), critical=False)
            .sign(self._key, hashes.SHA256())
        )
        chain = b"".join(c.public_bytes(serialization.Encoding.PEM) for c in (certificate, self._certificate))
        return IssuedCertificate(
            chain_pem=chain.decode(),
            sha256=certificate.fingerprint(hashes.SHA256()).hex(),
            expires_at=not_after,
        )
