"""A tenant's sign-in through its own identity provider: its proven domains and its connection (issue #37, ADR-0032).

`federation_of` turns a connection into what Keycloak is told. It is a pure function, so the exact configuration for
each provider is tested without one. Horizon builds the addresses of the OIDC providers it knows, since Keycloak calls
them itself: a tenant never chooses where it connects. Any other provider uses SAML, which the browser carries.
"""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from cryptography import x509

from horizon.core.permissions import ROLES
from horizon.modules.tenancy.domain.errors import InvalidSsoSettings

MAX_DOMAINS = 10
MAX_PAIRS = 50
MAX_CERTIFICATES = 2
SSO_BUDGET = timedelta(hours=1)  # the longest a change runs; past it, its workflow is gone
SSO_LOST = "change_lost"
ENDS_SOON = timedelta(days=30)
KEPT_SECRET = "**********"  # noqa: S105 - what Keycloak shows for a secret, and keeps the one it has when sent
_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = rf"(?=.{{4,220}}$)({_LABEL}\.)+[a-z]([a-z0-9-]{{0,61}}[a-z0-9])?"
OKTA_HOST = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.okta\.com"
_SIGN_IN_URL = re.compile(rf"https://({_LABEL}\.)+[a-z]([a-z0-9-]{{0,61}}[a-z0-9])?(/[\x21-\x7e]*)?", re.ASCII)


class DomainState(StrEnum):
    PENDING = "pending"  # not proven, or the last check did not find the record
    CHECKING = "checking"
    PROVEN = "proven"
    REMOVING = "removing"


class SsoStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class Provider(StrEnum):
    ENTRA = "entra"
    GOOGLE = "google"
    OKTA = "okta"
    SAML = "saml"


@dataclass(frozen=True, slots=True)
class Domain:
    id: UUID
    name: str
    token: str  # the value of the DNS record; not a secret
    state: DomainState
    error_code: str | None
    changed_at: datetime
    proven_at: datetime | None = None

    @property
    def record_name(self) -> str:
        return f"_horizon-verification.{self.name}"

    @property
    def record_value(self) -> str:
        return f"horizon-verification={self.token}"

    def outcome(self, now: datetime) -> tuple[DomainState, str | None]:
        """The state, and why the last change failed: one whose workflow is gone is no longer being made."""
        if self.state in (DomainState.CHECKING, DomainState.REMOVING) and now - self.changed_at > SSO_BUDGET:
            state = DomainState.PENDING if self.state is DomainState.CHECKING else self.state
            return state, self.error_code or SSO_LOST
        return self.state, self.error_code


@dataclass(frozen=True, slots=True)
class Attributes:
    """The names of the attributes a SAML provider sends."""

    email: str = "email"
    groups: str = "groups"
    first_name: str = "firstName"
    last_name: str = "lastName"


@dataclass(frozen=True, slots=True)
class ProviderSettings:
    """What names the tenant's provider. Which fields are set depends on `provider`; none is a secret."""

    provider: Provider
    client_id: str | None = None  # OIDC
    directory_id: str | None = None  # Entra ID
    host: str | None = None  # Okta
    entity_id: str | None = None  # SAML, as the next ones
    sign_in_url: str | None = None
    certificates: tuple[str, ...] = ()  # DER in base64
    attributes: Attributes = Attributes()


@dataclass(frozen=True, slots=True)
class GroupRole:
    """Members of the provider's group hold the role."""

    group: str
    role: str


@dataclass(frozen=True, slots=True)
class Connection:
    settings: ProviderSettings
    pairs: tuple[GroupRole, ...]
    enabled: bool
    secret_ends_on: date | None
    sign_out: bool  # whether everybody who came through it is still to be signed out
    version: int  # counts the changes asked for
    status: SsoStatus
    error_code: str | None
    changed_at: datetime

    def outcome(self, now: datetime) -> tuple[SsoStatus, str | None]:
        if self.status is SsoStatus.RUNNING and now - self.changed_at > SSO_BUDGET:
            return SsoStatus.FAILED, SSO_LOST
        return self.status, self.error_code


@dataclass(frozen=True, slots=True)
class Endpoints:
    """Where an OIDC provider answers."""

    issuer: str
    authorization: str
    token: str
    keys: str
    user_info: str | None = None


@dataclass(frozen=True, slots=True)
class Mapper:
    """What Keycloak does with a claim or an attribute at a sign-in."""

    name: str
    kind: str
    config: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class Federation:
    """A connection as Keycloak has it. `mappers` are all of them, by name."""

    alias: str
    protocol: str  # Keycloak's `providerId`
    enabled: bool
    config: Mapping[str, str] = field(repr=False)  # may hold the client secret
    mappers: tuple[Mapper, ...]

    @property
    def source(self) -> tuple[str, ...]:
        """What decides who somebody is. With another source, the accounts it made could not sign in again."""
        return source_of(self.protocol, self.config)


def source_of(protocol: str, config: Mapping[str, str]) -> tuple[str, ...]:
    names = ("idpEntityId",) if protocol == "saml" else ("issuer", "clientId")
    return (protocol, *(config.get(name, "") for name in names))


def endpoints_of(settings: ProviderSettings) -> Endpoints:
    """The addresses of an OIDC provider, built from its own documentation and never from an address a tenant typed."""
    match settings.provider:
        case Provider.ENTRA:
            base = f"https://login.microsoftonline.com/{settings.directory_id}"
            return Endpoints(
                f"{base}/v2.0",
                f"{base}/oauth2/v2.0/authorize",
                f"{base}/oauth2/v2.0/token",
                f"{base}/discovery/v2.0/keys",
            )
        case Provider.GOOGLE:
            return Endpoints(
                "https://accounts.google.com",
                "https://accounts.google.com/o/oauth2/v2/auth",
                "https://oauth2.googleapis.com/token",
                "https://www.googleapis.com/oauth2/v3/certs",
            )
        case Provider.OKTA:
            base = f"https://{settings.host}"
            return Endpoints(
                base,
                f"{base}/oauth2/v1/authorize",
                f"{base}/oauth2/v1/token",
                f"{base}/oauth2/v1/keys",
                f"{base}/oauth2/v1/userinfo",
            )
        case Provider.SAML:
            raise ValueError("a SAML provider has no OIDC addresses")


def domain_filter(domains: Sequence[str], *, whole_address: bool) -> str:
    """The expression a claim must match: an address in one of the domains, or one of the domains itself. With no
    domain nothing matches."""
    names = "|".join(re.escape(name) for name in sorted(domains))
    if not names:
        return "(?!)"
    return f"(?i)[^@]+@({names})" if whole_address else f"(?i)({names})"


def federation_of(
    alias: str,
    connection: Connection,
    domains: Sequence[str],
    *,
    our_entity_id: str,
    secret: str | None,
    unmatched: Callable[[], str],
    endpoints: Callable[[ProviderSettings], Endpoints] = endpoints_of,
) -> Federation:
    """What Keycloak is told. `secret` None keeps the client secret it has. `unmatched` makes a group name that no
    provider sends, for the roles without a pair."""
    settings = connection.settings
    enabled = connection.enabled and bool(domains)
    # IMPORT: the address and the name are read at the first sign-in only, so that no later change at the provider
    # moves an account to another address. The rules for roles are the exception, and are read at every sign-in.
    config = {"syncMode": "IMPORT"}
    if settings.provider is Provider.SAML:
        config |= {
            "entityId": our_entity_id,
            "idpEntityId": settings.entity_id or "",
            "singleSignOnServiceUrl": settings.sign_in_url or "",
            "signingCertificate": ",".join(settings.certificates),
            "validateSignature": "true",
            "wantAssertionsSigned": "true",
            "wantAuthnRequestsSigned": "false",
            "nameIDPolicyFormat": "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent",
            "principalType": "SUBJECT",
            "postBindingResponse": "true",
            "postBindingAuthnRequest": "false",
            "useMetadataDescriptorUrl": "false",
        }
        return Federation(alias, "saml", enabled, config, (*_profile(settings), *_roles(connection, unmatched)))
    found = endpoints(settings)
    google = settings.provider is Provider.GOOGLE
    config |= {
        "issuer": found.issuer,
        "authorizationUrl": found.authorization,
        "tokenUrl": found.token,
        "jwksUrl": found.keys,
        "useJwksUrl": "true",
        "validateSignature": "true",
        "clientId": settings.client_id or "",
        "clientSecret": secret or KEPT_SECRET,
        "clientAuthMethod": "client_secret_post",
        "pkceEnabled": "true",
        "pkceMethod": "S256",
        "defaultScope": "openid email profile" + (" groups" if settings.provider is Provider.OKTA else ""),
        "disableUserInfo": "false" if found.user_info else "true",
        # Checked before any account is made. `hd` is the Workspace domain that Google vouches for: a consumer account
        # can have a company's address, and has no `hd`.
        "filteredByClaim": "true",
        "claimFilterName": "hd" if google else "email",
        "claimFilterValue": domain_filter(domains, whole_address=not google),
    }
    if found.user_info:
        config["userInfoUrl"] = found.user_info
    return Federation(alias, "oidc", enabled, config, _roles(connection, unmatched))


def _profile(settings: ProviderSettings) -> tuple[Mapper, ...]:
    names = settings.attributes
    return tuple(
        Mapper(
            f"profile:{ours}",
            "saml-user-attribute-idp-mapper",
            {"syncMode": "IMPORT", "user.attribute": ours, "attribute.name": theirs},
        )
        for ours, theirs in (("email", names.email), ("firstName", names.first_name), ("lastName", names.last_name))
    )


ROLE_MAPPER = "role:"
NO_GROUP = ":none"


def _roles(connection: Connection, unmatched: Callable[[], str]) -> tuple[Mapper, ...]:
    """With pairs, a rule for every role of the API: Keycloak leaves a role alone once no rule names it, so a role
    without a pair gets one that nothing matches, which takes the role away at the next sign-in."""
    if not connection.pairs:
        return ()
    found = []
    for role in sorted(ROLES):
        groups = sorted({pair.group for pair in connection.pairs if pair.role == role})
        for group in groups:
            found.append(_role(connection.settings, f"{ROLE_MAPPER}{role}:{_short(group)}", group, role))
        if not groups:
            found.append(_role(connection.settings, f"{ROLE_MAPPER}{role}{NO_GROUP}", unmatched(), role))
    return tuple(found)


def _role(settings: ProviderSettings, name: str, group: str, role: str) -> Mapper:
    common = {"syncMode": "FORCE", "role": f"horizon-api.{role}"}
    if settings.provider is Provider.SAML:
        where = {"attribute.name": settings.attributes.groups, "attribute.value": group}
        return Mapper(name, "saml-role-idp-mapper", {**common, **where})
    return Mapper(name, "oidc-role-idp-mapper", {**common, "claim": "groups", "claim.value": group})


def _short(group: str) -> str:
    return hashlib.sha256(group.encode()).hexdigest()[:32]


def normal_domain(value: str) -> str:
    name = value.strip().lower().rstrip(".")
    if not re.fullmatch(DOMAIN, name, re.ASCII):
        raise ValueError("a domain is a DNS name, such as example.com")
    return name


def checked_sign_in_url(value: str) -> str:
    if len(value) > 2048 or not _SIGN_IN_URL.fullmatch(value):
        raise ValueError("an https:// address with a DNS name, without a user, a port or spaces")
    return value


def checked_secret(value: str) -> str:
    """Keycloak reads these as something else: its own mask keeps the secret it has, and `${` names one in a vault."""
    if value == KEPT_SECRET or "${" in value:
        raise ValueError("not a client secret")
    return value


def certificate_of(value: str) -> str:
    """An X.509 certificate in PEM, or its base64 alone, as base64 of the DER. Raises `ValueError`."""
    text = re.sub(r"-----(BEGIN|END) CERTIFICATE-----|\s", "", value)
    try:
        der = base64.b64decode(text, validate=True)
        x509.load_der_x509_certificate(der)
    except ValueError:
        raise ValueError("an X.509 certificate in PEM") from None
    return base64.b64encode(der).decode()


def ends_at(certificate: str) -> datetime:
    return x509.load_der_x509_certificate(base64.b64decode(certificate)).not_valid_after_utc


def check_settings(
    settings: ProviderSettings, pairs: Sequence[GroupRole], now: datetime, *, enabled: bool = True
) -> None:
    """Raises `InvalidSsoSettings` for what the shape of a request cannot tell. A connection can always be switched off,
    also once its certificate ended."""
    if settings.provider is Provider.GOOGLE and pairs:
        raise InvalidSsoSettings("Google sends no groups over OIDC: connect it through SAML to map groups")
    if enabled and any(ends_at(each) <= now for each in settings.certificates):
        raise InvalidSsoSettings("a certificate has already ended")


def soon(ends: datetime | date | None, now: datetime) -> bool:
    if ends is None:
        return False
    at = ends if isinstance(ends, datetime) else datetime(ends.year, ends.month, ends.day, tzinfo=UTC)
    return at - now <= ENDS_SOON
