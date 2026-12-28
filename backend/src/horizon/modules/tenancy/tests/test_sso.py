"""What Keycloak is told of a tenant's connection, and what the API takes (issue #37), with neither."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import ValidationError

from horizon.core.permissions import ROLES
from horizon.modules.tenancy.domain.errors import InvalidSsoSettings
from horizon.modules.tenancy.domain.sso import (
    KEPT_SECRET,
    SSO_BUDGET,
    Connection,
    Federation,
    GroupRole,
    Provider,
    ProviderSettings,
    SsoStatus,
    certificate_of,
    check_settings,
    domain_filter,
    ends_at,
    federation_of,
    normal_domain,
    soon,
)
from horizon.modules.tenancy.http.sso import SsoConnectionIn, SsoConnectionOut

NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
DIRECTORY = "00000000-0000-4000-8000-000000000001"


def certificate(ends: datetime) -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic")])
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(ends - timedelta(days=365))
        .not_valid_after(ends)
        .sign(key, hashes.SHA256())
    )
    return made.public_bytes(serialization.Encoding.PEM).decode()


def connection(settings: ProviderSettings, *pairs: tuple[str, str], enabled: bool = True) -> Connection:
    given = tuple(GroupRole(*pair) for pair in pairs)
    return Connection(settings, given, enabled, None, False, 1, SsoStatus.RUNNING, None, NOW)


def federation(settings: ProviderSettings, *pairs: tuple[str, str], domains: tuple[str, ...] = ("acme.com",)) -> Any:  # noqa: ANN401
    made: Federation = federation_of(
        "acme",
        connection(settings, *pairs),
        domains,
        our_entity_id="https://id.example.test/realms/horizon",
        secret=None,
        unmatched=lambda: "nobody",
    )
    return made


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (
            ProviderSettings(Provider.ENTRA, client_id="app", directory_id=DIRECTORY),
            {
                "issuer": f"https://login.microsoftonline.com/{DIRECTORY}/v2.0",
                "authorizationUrl": f"https://login.microsoftonline.com/{DIRECTORY}/oauth2/v2.0/authorize",
                "tokenUrl": f"https://login.microsoftonline.com/{DIRECTORY}/oauth2/v2.0/token",
                "jwksUrl": f"https://login.microsoftonline.com/{DIRECTORY}/discovery/v2.0/keys",
                "claimFilterName": "email",
                "claimFilterValue": r"(?i)[^@]+@(acme\.com)",
            },
        ),
        (
            ProviderSettings(Provider.GOOGLE, client_id="app"),
            {
                "issuer": "https://accounts.google.com",
                "authorizationUrl": "https://accounts.google.com/o/oauth2/v2/auth",
                "tokenUrl": "https://oauth2.googleapis.com/token",
                "jwksUrl": "https://www.googleapis.com/oauth2/v3/certs",
                "claimFilterName": "hd",
                "claimFilterValue": r"(?i)(acme\.com)",
            },
        ),
        (
            ProviderSettings(Provider.OKTA, client_id="app", host="acme.okta.com"),
            {
                "issuer": "https://acme.okta.com",
                "tokenUrl": "https://acme.okta.com/oauth2/v1/token",
                "userInfoUrl": "https://acme.okta.com/oauth2/v1/userinfo",
                "defaultScope": "openid email profile groups",
                "claimFilterName": "email",
            },
        ),
    ],
)
def test_keycloak_is_told_exactly_this_of_each_oidc_provider(
    settings: ProviderSettings, expected: dict[str, str]
) -> None:
    made = federation(settings)
    always = {
        "syncMode": "IMPORT",
        "validateSignature": "true",
        "useJwksUrl": "true",
        "pkceEnabled": "true",
        "filteredByClaim": "true",
        "clientId": "app",
        "clientSecret": KEPT_SECRET,
    }
    assert (made.protocol, made.enabled) == ("oidc", True)
    assert {name: made.config[name] for name in (*expected, *always)} == expected | always


def test_keycloak_is_told_exactly_this_of_a_saml_provider() -> None:
    settings = ProviderSettings(
        Provider.SAML, entity_id="urn:acme", sign_in_url="https://id.acme.com/sso", certificates=("AAA", "BBB")
    )
    made = federation(settings, ("g1", "viewer"))
    assert made.protocol == "saml" and made.config["signingCertificate"] == "AAA,BBB"
    for name in ("validateSignature", "wantAssertionsSigned"):
        assert made.config[name] == "true"
    assert made.config["useMetadataDescriptorUrl"] == "false"  # Keycloak calls nobody
    assert {each.name for each in made.mappers if each.config["syncMode"] == "IMPORT"} == {
        "profile:email",
        "profile:firstName",
        "profile:lastName",
    }


def test_with_pairs_every_role_has_a_rule_read_at_every_sign_in() -> None:
    settings = ProviderSettings(Provider.ENTRA, client_id="app", directory_id=DIRECTORY)
    assert federation(settings).mappers == ()  # without pairs, tenant admins give the roles

    rules = federation(settings, ("g1", "viewer"), ("g2", "viewer"), ("g1", "approver")).mappers

    assert {each.config["role"] for each in rules} == {f"horizon-api.{role}" for role in ROLES}
    assert {each.config["syncMode"] for each in rules} == {"FORCE"}
    given = {(each.config["claim.value"], each.config["role"]) for each in rules}
    assert {pair for pair in given if pair[0] != "nobody"} == {
        ("g1", "horizon-api.viewer"),
        ("g2", "horizon-api.viewer"),
        ("g1", "horizon-api.approver"),
    }
    assert len({each.name for each in rules}) == len(rules)


def test_only_whole_addresses_of_a_proven_domain_pass() -> None:
    passes = re.compile(domain_filter(["acme.com", "acme.com.br"], whole_address=True))
    assert all(passes.fullmatch(each) for each in ("ana@acme.com", "Ana@ACME.com", "a.b+c@acme.com.br"))
    refused = ("ana@acme.com.evil.test", "ana@sub.acme.com", "ana@acmexcom", "ana@evil.test@acme.com", "@acme.com", "")
    assert not any(passes.fullmatch(each) for each in refused)
    assert not re.compile(domain_filter([], whole_address=True)).fullmatch("ana@acme.com")


def test_without_a_proven_domain_a_connection_is_off() -> None:
    settings = ProviderSettings(Provider.GOOGLE, client_id="app")
    assert federation(settings, domains=()).enabled is False


@pytest.mark.parametrize("name", ["com", "acme", "10.0.0.1", "acme..com", "-a.com", "acme.com/x", "a b.com", "é.com"])
def test_what_is_no_domain_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="DNS name"):
        normal_domain(name)


def test_a_domain_is_kept_in_lower_case() -> None:
    assert normal_domain(" Acme.COM. ") == "acme.com"


def test_the_end_of_a_certificate_is_read_from_it() -> None:
    ends = NOW + timedelta(days=20)
    kept = certificate_of(certificate(ends))
    assert ends_at(kept) == ends and certificate_of(kept) == kept
    assert soon(ends, NOW) and not soon(ends + timedelta(days=20), NOW)
    assert soon(date(2027, 1, 10), NOW) and not soon(None, NOW)
    with pytest.raises(ValueError, match="X.509"):
        certificate_of("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----")


def test_what_cannot_work_is_refused() -> None:
    ended = certificate_of(certificate(NOW - timedelta(days=1)))
    with pytest.raises(InvalidSsoSettings, match="ended"):
        check_settings(ProviderSettings(Provider.SAML, certificates=(ended,)), (), NOW)
    check_settings(ProviderSettings(Provider.SAML, certificates=(ended,)), (), NOW, enabled=False)  # to switch it off
    with pytest.raises(InvalidSsoSettings, match="Google"):
        check_settings(ProviderSettings(Provider.GOOGLE), (GroupRole("g", "viewer"),), NOW)


@pytest.mark.parametrize(
    "provider",
    [
        {"provider": "entra", "client_id": "a", "directory_id": "common"},  # any directory at all
        {"provider": "okta", "client_id": "a", "host": "169.254.169.254"},
        {"provider": "okta", "client_id": "a", "host": "acme.okta.com.evil.test"},
        {"provider": "oidc", "client_id": "a", "issuer": "https://internal.example.test"},
        {"provider": "saml", "entity_id": "a", "sign_in_url": "http://id.acme.com", "certificates": ["x"]},
    ],
)
def test_a_tenant_never_chooses_an_address_that_keycloak_calls(provider: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SsoConnectionIn.model_validate({"provider": provider, "enabled": True})


@pytest.mark.parametrize("url", ["http://a.com/x", "https://u@a.com", "https://a.com:8443/", "https://a.com/a b"])
def test_a_sign_in_page_is_an_https_address(url: str) -> None:
    given = {"provider": "saml", "entity_id": "a", "sign_in_url": url, "certificates": [certificate(NOW)]}
    with pytest.raises(ValidationError, match="https"):
        SsoConnectionIn.model_validate({"provider": given, "enabled": True})


def test_a_change_whose_workflow_is_gone_has_failed() -> None:
    lost = connection(ProviderSettings(Provider.GOOGLE, client_id="app"))
    assert lost.outcome(NOW + SSO_BUDGET) == (SsoStatus.RUNNING, None)
    assert lost.outcome(NOW + SSO_BUDGET + timedelta(seconds=1)) == (SsoStatus.FAILED, "change_lost")
    assert "secret" not in " ".join(name for name in SsoConnectionOut.model_fields if not name.startswith("client_"))
