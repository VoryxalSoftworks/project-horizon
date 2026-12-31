"""The tables tenancy.sso_domains and tenancy.sso_connections (migration 20261228_2000_sso), tenant tables under forced
RLS. The API writes what is asked for and cannot read the client secret; the identity worker writes how it ended."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Integer,
    LargeBinary,
    MetaData,
    Row,
    Table,
    Text,
    Uuid,
    delete,
    func,
    null,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.tenancy.domain.sso import (
    Attributes,
    Connection,
    Domain,
    DomainState,
    GroupRole,
    Provider,
    ProviderSettings,
    SsoStatus,
)
from horizon.modules.tenancy.infrastructure.sso_secrets import SealedSecret

MAX_EARLIER = 10  # changes of the pairs in a row that were not made
metadata = MetaData(schema="tenancy")
domains = Table(
    "sso_domains",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    Column("token", Text, nullable=False),
    Column("state", Text, nullable=False),
    Column("error_code", Text),
    Column("changed_at", DateTime(timezone=True)),
    Column("proven_at", DateTime(timezone=True)),
)
connections = Table(
    "sso_connections",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("provider", Text, nullable=False),
    Column("settings", JSONB, nullable=False),
    Column("pairs", JSONB, nullable=False),
    Column("earlier_pairs", JSONB, nullable=False),  # each list that Keycloak can have until `pairs` are made
    Column("enabled", Boolean, nullable=False),
    Column("secret_ends_on", Date),
    Column("secret", LargeBinary),
    Column("secret_key", LargeBinary),
    Column("sign_out", Boolean, nullable=False),
    Column("version", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("error_code", Text),
    Column("changed_at", DateTime(timezone=True)),
    Column("reminded", ARRAY(Text), nullable=False),  # the ends that tenant admins were told of (sso_reminders)
)
# What the API may read: never the secret.
_SHOWN = [each for each in connections.c if each.name not in {"tenant_id", "secret", "secret_key"}]


def _domain(row: Row[Any]) -> Domain:
    return Domain(
        row.id, row.name, row.token, DomainState(row.state), row.error_code, row.changed_at, proven_at=row.proven_at
    )


def _settings(provider: str, stored: Mapping[str, Any]) -> ProviderSettings:
    values = {**stored, "certificates": tuple(stored.get("certificates", ()))}
    values["attributes"] = Attributes(**stored["attributes"]) if "attributes" in stored else Attributes()
    return ProviderSettings(Provider(provider), **values)


async def all_domains(connection: AsyncConnection) -> list[Domain]:
    """The tenant's domains, at most `MAX_DOMAINS`, by name."""
    return [_domain(row) for row in await connection.execute(select(domains).order_by(domains.c.name))]


async def insert_domain(connection: AsyncConnection, tenant_id: UUID, domain: Domain) -> None:
    await connection.execute(
        insert(domains).values(
            tenant_id=tenant_id, id=domain.id, name=domain.name, token=domain.token, state=domain.state.value
        )
    )


async def set_domain(
    connection: AsyncConnection,
    domain: Domain,
    state: DomainState,
    *,
    error_code: str | None = None,
) -> bool:
    """False, and nothing written, when the domain is no longer in the state it was read in: a removal asked for
    meanwhile is never overwritten."""
    values: dict[str, object] = {"state": state.value, "error_code": error_code, "changed_at": func.now()}
    if state is DomainState.PROVEN:
        values["proven_at"] = func.now()
    written = await connection.execute(
        update(domains).where(domains.c.id == domain.id, domains.c.state == domain.state.value).values(**values)
    )
    return written.rowcount == 1


async def delete_domain(connection: AsyncConnection, domain_id: UUID) -> None:
    await connection.execute(delete(domains).where(domains.c.id == domain_id))


def _connection(row: Row[Any]) -> Connection:
    return Connection(
        settings=_settings(row.provider, row.settings),
        pairs=tuple(GroupRole(**pair) for pair in row.pairs),
        enabled=row.enabled,
        secret_ends_on=row.secret_ends_on,
        sign_out=row.sign_out,
        version=row.version,
        status=SsoStatus(row.status),
        error_code=row.error_code,
        changed_at=row.changed_at,
    )


async def get_connection(connection: AsyncConnection) -> Connection | None:
    row = (await connection.execute(select(*_SHOWN))).one_or_none()
    return None if row is None else _connection(row)


async def lock_reminded(connection: AsyncConnection) -> tuple[Connection, tuple[str, ...]] | None:
    """The connection and what was told of its ends, locked until the transaction ends."""
    row = (await connection.execute(select(*_SHOWN).with_for_update())).one_or_none()
    return None if row is None else (_connection(row), tuple(row.reminded))


async def set_reminded(connection: AsyncConnection, told: Sequence[str]) -> None:
    await connection.execute(update(connections).values(reminded=list(told)))


async def put_connection(
    connection: AsyncConnection,
    tenant_id: UUID,
    settings: ProviderSettings,
    pairs: Sequence[GroupRole],
    *,
    enabled: bool,
    secret_ends_on: date | None,
    secret: SealedSecret | None,
    sign_out: bool,
    version: int,
) -> bool:
    """Write what is asked for. Without `secret`, one that still waits for the worker stays. False, and nothing written,
    when the version before this one is no longer the last."""
    # The API's requests about a connection come one after the other, so nobody else replaces these pairs meanwhile.
    earlier = await pairs_known(connection) or [()]
    if len(earlier) > MAX_EARLIER:
        # The first is the last one that was made. The empty one stands for those left out: with it no role is taken.
        earlier = [earlier[0], (), *earlier[-(MAX_EARLIER - 1) :]]
    stored = {name: value for name, value in asdict(settings).items() if name != "provider" and value}
    values: dict[str, object] = {
        "provider": settings.provider.value,
        "settings": stored,
        "pairs": [asdict(pair) for pair in pairs],
        "earlier_pairs": [[asdict(pair) for pair in each] for each in earlier],
        "enabled": enabled,
        "secret_ends_on": secret_ends_on,
        "sign_out": sign_out,
        "version": version,
        "status": SsoStatus.RUNNING.value,
        "error_code": None,
    }
    if secret is not None:
        values |= {"secret": secret.data, "secret_key": secret.wrapped_key}
    statement = insert(connections).values(tenant_id=tenant_id, **values)
    written = await connection.execute(
        statement.on_conflict_do_update(
            index_elements=["tenant_id"],
            set_={**values, "changed_at": func.now()},
            where=connections.c.version == version - 1,
        ).returning(connections.c.version)
    )
    return written.scalar_one_or_none() is not None


async def waiting_secret(connection: AsyncConnection) -> SealedSecret | None:
    """The client secret that Keycloak does not have yet. For the worker: the API may not read it."""
    row = (await connection.execute(select(connections.c.secret, connections.c.secret_key))).one_or_none()
    return None if row is None or row.secret is None else SealedSecret(row.secret, row.secret_key)


async def finish_connection(connection: AsyncConnection, version: int, *, error_code: str | None) -> None:
    """How this version ended. Once it is made, Keycloak has the secret and our copy goes,
    and everybody who had to be was signed out."""
    status = SsoStatus.DONE if error_code is None else SsoStatus.FAILED
    values: dict[str, object] = {"status": status.value, "error_code": error_code}
    if error_code is None:
        values |= {"secret": null(), "secret_key": null(), "sign_out": False}
    await connection.execute(update(connections).where(connections.c.version == version).values(**values))


async def pairs_known(connection: AsyncConnection) -> list[tuple[GroupRole, ...]]:
    """Every list of pairs that can be what decides at a sign-in: the one that was made or, while the last change is not
    made, the one asked for and each that came before it. A change may have stopped half way, or been replaced by the
    next one. None without a connection."""
    columns = connections.c.status, connections.c.pairs, connections.c.earlier_pairs
    row = (await connection.execute(select(*columns))).one_or_none()
    if row is None:
        return []
    lists = [row.pairs] if row.status == SsoStatus.DONE.value else [*(row.earlier_pairs or [[]]), row.pairs]
    found: list[tuple[GroupRole, ...]] = []
    for pairs in lists:
        each = tuple(sorted((GroupRole(**pair) for pair in pairs), key=lambda pair: (pair.group, pair.role)))
        if each not in found:
            found.append(each)
    return found


async def groups_decide(connection: AsyncConnection) -> bool:
    """Whether the roles of the people who come through the tenant's provider are its groups'."""
    found = await connection.execute(select(func.jsonb_array_length(connections.c.pairs)))
    return bool(found.scalar_one_or_none())
