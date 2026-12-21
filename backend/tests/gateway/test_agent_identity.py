"""An agent's certificate makes the tenant context, and nothing else does (issue #103, 08 §4.1)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from urllib.parse import quote

import pytest
from agent_certs import NOW, TestCA, fingerprint, forwarded

from horizon.modules.ingestion.api import AgentRefused
from horizon_gateway.identity import AgentCertificates, agent_uri

TENANT, AGENT = uuid.uuid4(), uuid.uuid4()


def test_a_valid_certificate_names_its_tenant_and_agent(agent_ca: TestCA) -> None:
    certificate = agent_ca.issue(TENANT, AGENT)

    found = AgentCertificates(agent_ca.pem).verify(forwarded(certificate))

    assert (found.tenant_id, found.agent_id, found.sha256) == (TENANT, AGENT, fingerprint(certificate))


def test_a_certificate_of_another_ca_is_refused(agent_ca: TestCA) -> None:
    other = TestCA.new("Somebody else's CA")

    with pytest.raises(AgentRefused):
        AgentCertificates(agent_ca.pem).verify(forwarded(other.issue(TENANT, AGENT)))


@pytest.mark.parametrize("days", [(-30, -1), (2, 30)], ids=["expired", "not-yet-valid"])
def test_a_certificate_outside_its_dates_is_refused(agent_ca: TestCA, days: tuple[int, int]) -> None:
    with pytest.raises(AgentRefused):
        AgentCertificates(agent_ca.pem).verify(forwarded(agent_ca.issue(TENANT, AGENT, days=days)))


def test_a_certificate_for_servers_only_is_refused(agent_ca: TestCA) -> None:
    with pytest.raises(AgentRefused):
        AgentCertificates(agent_ca.pem).verify(forwarded(agent_ca.issue(TENANT, AGENT, client_auth=False)))


@pytest.mark.parametrize(
    "uris",
    [
        ["https://agents.example/whoever"],
        [agent_uri(TENANT, AGENT), agent_uri(uuid.uuid4(), AGENT)],
        [f"urn:horizon:agent:{TENANT}"],
        [f"urn:horizon:agent:{TENANT}:{AGENT}:extra"],
    ],
    ids=["no-agent-uri", "two-agents", "no-agent-id", "trailing"],
)
def test_a_certificate_must_name_exactly_one_agent(agent_ca: TestCA, uris: list[str]) -> None:
    with pytest.raises(AgentRefused):
        AgentCertificates(agent_ca.pem).verify(forwarded(agent_ca.issue(TENANT, AGENT, uris=uris)))


@pytest.mark.parametrize("header", [None, "", "not a certificate", quote("-----BEGIN CERTIFICATE-----\nAA\n")])
def test_a_request_without_a_readable_certificate_is_refused(agent_ca: TestCA, header: str | None) -> None:
    with pytest.raises(AgentRefused):
        AgentCertificates(agent_ca.pem).verify(header)


def test_an_oversized_header_is_refused_before_parsing(agent_ca: TestCA) -> None:
    with pytest.raises(AgentRefused):
        AgentCertificates(agent_ca.pem).verify("A" * 20_000)


def test_the_verification_time_is_the_clock(agent_ca: TestCA) -> None:
    certificate = forwarded(agent_ca.issue(TENANT, AGENT, days=(-1, 1)))
    verifier = AgentCertificates(agent_ca.pem)

    assert verifier.verify(certificate, now=NOW).agent_id == AGENT
    with pytest.raises(AgentRefused):
        verifier.verify(certificate, now=NOW + timedelta(days=2))


def test_an_empty_ca_bundle_is_a_configuration_error() -> None:
    with pytest.raises(ValueError, match="no certificate"):
        AgentCertificates("")
