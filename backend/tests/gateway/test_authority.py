"""The agent CA signs what enrolment and rotation entitle, and nothing the agent asks for (issue #34, ADR-0021)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from agent_certs import NOW, TestCA, forwarded, leaf, signing_request
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID

from horizon.modules.ingestion.api import AgentRefused, EnrolmentCode
from horizon_gateway.authority import LIFETIME, AgentAuthority, InvalidCertificateRequest, check_request
from horizon_gateway.identity import AgentCertificates, agent_uri

TENANT, AGENT = uuid.uuid4(), uuid.uuid4()


def test_a_signed_certificate_names_only_the_agent_and_passes_the_gateway(agent_ca: TestCA) -> None:
    key, csr = signing_request(uri=agent_uri(uuid.uuid4(), uuid.uuid4()))  # asks for another agent's name
    issued = AgentAuthority(agent_ca.pem, agent_ca.key_pem).issue(check_request(csr), TENANT, AGENT, now=NOW)

    certificate = leaf(issued.chain_pem)
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert [n.value for n in names] == [agent_uri(TENANT, AGENT)]
    assert certificate.public_key() == key.public_key()
    usage = certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usage) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    assert certificate.not_valid_after_utc - NOW == LIFETIME == issued.expires_at - NOW
    assert issued.sha256 == certificate.fingerprint(hashes.SHA256()).hex()
    verified = AgentCertificates(agent_ca.pem).verify(forwarded(certificate))
    assert (verified.tenant_id, verified.agent_id, verified.sha256) == (TENANT, AGENT, issued.sha256)


def test_a_certificate_never_outlives_the_ca(agent_ca: TestCA) -> None:
    _, csr = signing_request()
    later = agent_ca.certificate.not_valid_after_utc - timedelta(days=3)
    issued = AgentAuthority(agent_ca.pem, agent_ca.key_pem).issue(check_request(csr), TENANT, AGENT, now=later)
    assert issued.expires_at == agent_ca.certificate.not_valid_after_utc


def test_a_request_with_another_key_type_or_a_bad_signature_is_refused() -> None:
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([]))
        .sign(rsa_key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode()
    )
    p384 = ec.generate_private_key(ec.SECP384R1())
    _, p384_csr = signing_request(p384)  # type: ignore[arg-type]
    _, good = signing_request()
    forged = good.replace(good.splitlines()[-3], good.splitlines()[-3][:-4] + "AAAA")
    for csr in (rsa_csr, p384_csr, forged, "not a csr", "x" * 5_000):
        with pytest.raises(InvalidCertificateRequest):
            check_request(csr)


def test_the_authority_needs_the_key_of_a_ca_in_the_bundle(agent_ca: TestCA) -> None:
    other = TestCA.new("another CA")
    with pytest.raises(ValueError, match="has the agent CA key"):
        AgentAuthority(agent_ca.pem, other.key_pem)
    assert AgentAuthority(other.pem + agent_ca.pem, agent_ca.key_pem)  # the CA's certificate among others


def test_an_enrolment_code_round_trips_and_anything_else_is_refused() -> None:
    code = EnrolmentCode(TENANT, "a" * 32)
    assert EnrolmentCode.parse(f" {code} ") == code
    assert "a" * 32 not in repr(code)
    assert len(code.secret_sha256) == 64
    for text in ("", f"{TENANT}", f"{TENANT}.{'a' * 31}", f"{TENANT}.{'A' * 32}", f"x.{'a' * 32}", f"{code}.x"):
        with pytest.raises(AgentRefused):
            EnrolmentCode.parse(text)
