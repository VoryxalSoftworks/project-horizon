"""HTTP routes of a tenant's sign-in through its own identity provider (issue #37, ADR-0032). Keep handlers thin.

- `sso.manage` for all of them. The tenant comes only from the verified access token.
- The API changes nothing in Keycloak: a change answers 202 and is made by the identity worker. `GET /v1/sso` says how
  it ended. A client secret goes in and never comes out.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, model_validator

from horizon.core.auditing import audited, not_audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database, Workflows
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.codec import TenantKeys
from horizon.modules.audit.api import Caller
from horizon.modules.tenancy.application import sso_requests as service
from horizon.modules.tenancy.domain.errors import (
    InvalidSsoSettings,
    SsoDomainInUse,
    SsoDomainLimit,
    SsoDomainNotFound,
    SsoDomainRequired,
    SsoSecretRequired,
    SsoUnavailable,
)
from horizon.modules.tenancy.domain.sso import (
    MAX_CERTIFICATES,
    MAX_DOMAINS,
    MAX_PAIRS,
    OKTA_HOST,
    Attributes,
    Connection,
    Domain,
    GroupRole,
    Provider,
    ProviderSettings,
    certificate_of,
    checked_secret,
    checked_sign_in_url,
    ends_at,
    normal_domain,
    soon,
)
from horizon.modules.tenancy.http.members import ETAG, Role
from horizon.modules.tenancy.workflows.sso_change_starter import start_sso_change

router = api_router(
    tags=["tenancy"], dependencies=[Depends(no_planning_data("the tenant's members, sign-in and flags"))]
)

MANAGE = Depends(require_permission(Permission.SSO_MANAGE))
_VISIBLE = r"^[\x21-\x7e]+$"
ClientId = Annotated[str, Field(min_length=1, max_length=255, pattern=_VISIBLE)]
AttributeName = Annotated[str, Field(min_length=1, max_length=255, pattern=_VISIBLE)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SsoDomainIn(_Model):
    name: Annotated[str, Field(min_length=4, max_length=254), AfterValidator(normal_domain)] = Field(
        description="A domain of the organization's e-mail addresses, such as `example.com`. Subdomains are their own"
    )


class SsoDomainOut(_Model):
    id: UUID
    name: str
    state: str = Field(description="pending, checking, proven or removing")
    error_code: str | None = Field(description="Why the last check did not prove it, or why it could not be removed")
    record_name: str = Field(description="The name of the DNS TXT record that proves the domain")
    record_value: str = Field(description="Its value")
    proven_at: datetime | None

    @classmethod
    def of(cls, domain: Domain) -> SsoDomainOut:
        state, error_code = domain.outcome(datetime.now(UTC))
        return cls(
            id=domain.id,
            name=domain.name,
            state=state.value,
            error_code=error_code,
            record_name=domain.record_name,
            record_value=domain.record_value,
            proven_at=domain.proven_at,
        )


def _checked(secret: SecretStr) -> SecretStr:
    checked_secret(secret.get_secret_value())
    return secret


class _OidcIn(_Model):
    client_id: ClientId
    client_secret: Annotated[SecretStr, AfterValidator(_checked)] | None = Field(
        None, min_length=1, max_length=1024, description="Leave out to keep the one there is. It cannot be read again"
    )
    client_secret_ends_on: date | None = Field(None, description="The last day it works, when it has one")


class EntraIn(_OidcIn):
    provider: Literal["entra"]
    directory_id: UUID = Field(description="The directory (tenant) id in Microsoft Entra ID")


class GoogleIn(_OidcIn):
    provider: Literal["google"]


class OktaIn(_OidcIn):
    provider: Literal["okta"]
    host: str = Field(max_length=80, pattern=f"^{OKTA_HOST}$", description="Such as `example.okta.com`")


class SamlIn(_Model):
    provider: Literal["saml"]
    entity_id: str = Field(min_length=1, max_length=1024, pattern=_VISIBLE)
    sign_in_url: Annotated[str, AfterValidator(checked_sign_in_url)] = Field(
        max_length=2048, description="Where the browser is sent to sign in, over HTTPS"
    )
    certificates: list[Annotated[str, Field(max_length=16_384), AfterValidator(certificate_of)]] = Field(
        min_length=1,
        max_length=MAX_CERTIFICATES,
        description="The provider's signing certificates in PEM: two while one replaces the other",
    )
    email_attribute: AttributeName = "email"
    groups_attribute: AttributeName = "groups"
    first_name_attribute: AttributeName = "firstName"
    last_name_attribute: AttributeName = "lastName"


class SsoGroupRole(_Model):
    group: str = Field(
        min_length=1,
        max_length=256,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="The group as the provider sends it: Entra ID, its id",
    )
    role: Role


class SsoConnectionIn(_Model):
    provider: Annotated[EntraIn | GoogleIn | OktaIn | SamlIn, Field(discriminator="provider")]
    groups: list[SsoGroupRole] = Field(
        default_factory=list,
        max_length=MAX_PAIRS,
        description="With any, the provider's groups decide every role at each sign-in. Without, tenant admins give "
        "roles in Horizon",
    )
    enabled: bool

    @model_validator(mode="after")
    def _each_pair_once(self) -> SsoConnectionIn:
        if len({(pair.group, pair.role) for pair in self.groups}) != len(self.groups):
            raise ValueError("name each pair of group and role once")
        return self

    def settings(self) -> ProviderSettings:
        given = self.provider
        match given:
            case SamlIn():
                return ProviderSettings(
                    Provider.SAML,
                    entity_id=given.entity_id,
                    sign_in_url=given.sign_in_url,
                    certificates=tuple(given.certificates),
                    attributes=Attributes(
                        email=given.email_attribute,
                        groups=given.groups_attribute,
                        first_name=given.first_name_attribute,
                        last_name=given.last_name_attribute,
                    ),
                )
            case EntraIn():
                return ProviderSettings(Provider.ENTRA, client_id=given.client_id, directory_id=str(given.directory_id))
            case OktaIn():
                return ProviderSettings(Provider.OKTA, client_id=given.client_id, host=given.host)
            case GoogleIn():
                return ProviderSettings(Provider.GOOGLE, client_id=given.client_id)


class SsoCertificateOut(_Model):
    certificate: str = Field(description="Base64 of its DER")
    ends_at: datetime
    ends_soon: bool = Field(description="Within 30 days, or ended")


class SsoConnectionOut(_Model):
    provider: str = Field(description="entra, google, okta or saml")
    client_id: str | None
    directory_id: str | None
    host: str | None
    entity_id: str | None
    sign_in_url: str | None
    certificates: list[SsoCertificateOut]
    email_attribute: str | None
    groups_attribute: str | None
    first_name_attribute: str | None
    last_name_attribute: str | None
    client_secret_ends_on: date | None
    client_secret_ends_soon: bool = Field(description="Within 30 days, or ended")
    groups: list[SsoGroupRole]
    enabled: bool = Field(description="What was asked for. It holds once `status` is done")
    status: str = Field(description="How the last change is going: running, done or failed")
    error_code: str | None = Field(description="Why it failed")

    @classmethod
    def of(cls, connection: Connection) -> SsoConnectionOut:
        now = datetime.now(UTC)
        status, error_code = connection.outcome(now)
        settings = connection.settings
        names = settings.attributes if settings.provider is Provider.SAML else None
        ends = [(each, ends_at(each)) for each in settings.certificates]
        return cls(
            provider=settings.provider.value,
            client_id=settings.client_id,
            directory_id=settings.directory_id,
            host=settings.host,
            entity_id=settings.entity_id,
            sign_in_url=settings.sign_in_url,
            certificates=[
                SsoCertificateOut(certificate=each, ends_at=ends, ends_soon=soon(ends, now)) for each, ends in ends
            ],
            email_attribute=names and names.email,
            groups_attribute=names and names.groups,
            first_name_attribute=names and names.first_name,
            last_name_attribute=names and names.last_name,
            client_secret_ends_on=connection.secret_ends_on,
            client_secret_ends_soon=soon(connection.secret_ends_on, now),
            groups=[SsoGroupRole.model_validate({"group": p.group, "role": p.role}) for p in connection.pairs],
            enabled=connection.enabled,
            status=status.value,
            error_code=error_code,
        )


class SsoOut(_Model):
    sign_in_path: str = Field(description="The page of the web app where the organization's people sign in")
    redirect_uri: str | None = Field(
        description="What to register at the provider: the redirect URI of OIDC, or the reply (ACS) URL of SAML"
    )
    entity_id: str | None = Field(description="What a SAML provider calls Horizon (the audience)")
    domains: list[SsoDomainOut] = Field(description=f"At most {MAX_DOMAINS}")
    connection: SsoConnectionOut | None

    @classmethod
    def of(cls, found: service.Sso, issuer: str | None) -> SsoOut:
        return cls(
            sign_in_path=f"/sso/{found.slug}",
            redirect_uri=None if issuer is None else f"{issuer.rstrip('/')}/broker/{found.slug}/endpoint",
            entity_id=None if issuer is None else issuer.rstrip("/"),
            domains=[SsoDomainOut.of(each) for each in found.domains],
            connection=None if found.connection is None else SsoConnectionOut.of(found.connection),
        )


@raises(SsoUnavailable)
def _tenant_keys(request: Request) -> TenantKeys:
    keys = getattr(request.app.state, "tenant_keys", None)
    if not isinstance(keys, TenantKeys):
        raise SsoUnavailable("no key service is configured to protect client secrets")
    return keys


def _starter(workflows: Workflows) -> service.StartSso:
    async def start(context: TenantContext) -> None:
        await start_sso_change(workflows, context)

    return start


Starter = Annotated[service.StartSso, Depends(_starter)]


@router.get("/sso", responses={200: {"headers": ETAG}}, dependencies=[MANAGE])
@raises()
async def read_sso(request: Request, identity: Identity, database: Database, response: Response) -> SsoOut:
    """The organization's domains, its connection and what to register at its provider. The `ETag` is the connection's
    version, also while there is none."""
    found = await service.read_sso(database, identity.tenant)
    response.headers["ETag"] = quoted(found.tag)
    return SsoOut.of(found, request.app.state.settings.oidc_issuer)


@router.post(
    "/sso/domains",
    status_code=201,
    dependencies=[MANAGE, Depends(not_idempotent("a tenant has a domain once: a repeat answers sso_domain_limit"))],
)
@audited("sso.domain_added")
@raises(SsoDomainLimit)
async def add_sso_domain(body: SsoDomainIn, identity: Identity, actor: Caller, database: Database) -> SsoDomainOut:
    """Add a domain. Publish the DNS TXT record in the answer, then ask for it to be verified."""
    return SsoDomainOut.of(await service.add_domain(database, identity.tenant, body.name, actor=actor))


@router.post(
    "/sso/domains/{domain_id}:verify",
    status_code=202,
    response_model=SsoDomainOut,
    dependencies=[MANAGE, Depends(not_idempotent("safe to repeat: the record is looked up again"))],
    openapi_extra=cost(10),
)
@not_audited("asks for a DNS record to be looked up; the domain that is proven is audited")
@raises(SsoDomainNotFound)
async def verify_sso_domain(domain_id: UUID, identity: Identity, database: Database, start: Starter) -> JSONResponse:
    """Look the DNS record up. Poll `GET /v1/sso` until the domain is no longer `checking`."""
    domain = await service.verify_domain(database, start, identity.tenant, domain_id)
    return JSONResponse(SsoDomainOut.of(domain).model_dump(mode="json"), status_code=202)


@router.delete("/sso/domains/{domain_id}", status_code=202, response_class=Response, dependencies=[MANAGE])
@audited("sso.domain_removal_requested")
@raises(SsoDomainNotFound, SsoDomainInUse)
async def remove_sso_domain(
    domain_id: UUID, identity: Identity, actor: Caller, database: Database, start: Starter
) -> Response:
    """Remove a domain. The accounts of its addresses that came through the provider are signed out and disabled. Ask
    again when it stays `removing` with an `error_code`."""
    await service.remove_domain(database, start, identity.tenant, domain_id, actor=actor)
    return Response(status_code=202)


@router.put("/sso/connection", status_code=202, response_class=Response, dependencies=[MANAGE], openapi_extra=cost(10))
@audited("sso.connection_requested")
@raises(InvalidSsoSettings, SsoSecretRequired, SsoDomainRequired)
async def put_sso_connection(
    body: SsoConnectionIn,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    keys: Annotated[TenantKeys, Depends(_tenant_keys)],
    start: Starter,
) -> Response:
    """Make the connection exactly this, on or off. `If-Match` names the version of `GET /v1/sso`. A change of the
    groups, or switching it off, signs out everybody who came through it. Without the last group, they also lose the
    roles that groups gave: give them roles in Horizon. It can fail with `sso_needs_local_admin`,
    `sso_provider_fixed` or `sso_domain_required`: poll `GET /v1/sso`."""
    given = body.provider
    secret = None if isinstance(given, SamlIn) or given.client_secret is None else given.client_secret
    await service.request_connection(
        database,
        keys,
        start,
        identity.tenant,
        settings=body.settings(),
        pairs=tuple(GroupRole(pair.group, pair.role) for pair in body.groups),
        enabled=body.enabled,
        secret=None if secret is None else secret.get_secret_value(),
        secret_ends_on=None if isinstance(given, SamlIn) else given.client_secret_ends_on,
        expected=expected,
        actor=actor,
    )
    return Response(status_code=202)
