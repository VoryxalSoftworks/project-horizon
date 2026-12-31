"""ClickHouse, the serving store (02-data-platform §4): a client of its HTTP interface, the tenants' identities
and their provisioning (08-multi-tenancy-and-security §4.2, ADR-0016).

The client sends only parameterized queries: values travel as `param_<name>` and the query names them as
`{name:Type}`, so no value is ever formatted into SQL. One HTTP connection pool serves every identity: the
credentials go with each request, so a thousand tenants do not need a thousand pools.

Each tenant has two users, both with its id fixed by a `CONST` setting, `SQL_tenant_id`, that no session can
change:
- `t_<tenant>`, the reader: role `<database>_reader` (`SELECT` only), profile `<database>_interactive`.
- `t_<tenant>_batch`, the loader: role `<database>_batch` (`INSERT` only), profile `<database>_batch`.
Row policies show a tenant user only the rows of its tenant, and only under the name of that tenant, and a check
constraint refuses any row of another tenant on insert, so neither a missing filter nor a forged row crosses tenants.
The profiles cap each user, and so each tenant (`clickhouse_sql/0002_identities.sql`).

One more user is not a tenant's: `<database>_retention`, role and profile of the same name, which may only delete
projection rows (`clickhouse_sql/0003_retention.sql`). Row policies do not limit deletes, so only the worker's
retention code holds it, and every delete it sends names its tenant (issue #281). Another is
`<database>_tenant_users`, with which a worker makes the users of a new tenant (`clickhouse_sql/0015_tenant_users.sql`,
ADR-0031): it creates users named `t_*`, changes none and reads nothing. The two of support access are in
`horizon.core.clickhouse_support`: their passwords are not derived.

Passwords are derived, never stored: `base64url(HMAC(key, user, version))`, made by the key service (KMS
deployed) under `HORIZON_CH_KEY`. ClickHouse keeps only their SHA-256. A new `HORIZON_CH_PASSWORD_VERSION`, then
`admin clickhouse-identities`, rotates all of them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import urlencode
from uuid import UUID

import httpx

from horizon.core.platform.key_service import KeyService, key_service_from_settings
from horizon.core.settings import SettingsError

if TYPE_CHECKING:
    from horizon.core.settings import Settings
    from horizon.core.tenancy import TenantContext

type Value = str | int | float | bool | UUID | date | None | Sequence[Value]
type Row = dict[str, object]

_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}")  # a database, role, profile or user name
_PASSWORD_CACHE = 50_000  # derived passwords kept per process (two per tenant, about 100 bytes each): one KMS call
# per user, not per query, up to 25,000 tenants a process serves
_ERROR_NAME = re.compile(r"\(([A-Z_]+)\)\s*(?:\(version .*\))?\s*$")  # "… (NAME) (version 26.8 (official build))"


class ClickHouseError(Exception):
    """A query ClickHouse refused. The message has its code and name only: its own text may quote values."""

    def __init__(self, code: int, name: str) -> None:
        super().__init__(f"ClickHouse error {code} ({name})")
        self.code = code
        self.name = name


UNREACHABLE = -1  # no answer: the connection failed or timed out; the statement may still have run

# Codes a later attempt may not get: the server was busy, a user's cap was reached, or no answer came. A memory
# limit (241) is left out: the same statement on the same data meets it again.
RETRYABLE = frozenset({UNREACHABLE, 159, 202, 209, 210, 242, 252})
INSERT_TIMEOUT_SECONDS = 660.0  # the batch profile's 600 s for a statement, and a margin for the upload
_ADDRESS = 60_000  # characters of a request's address: ClickHouse takes 65,536, and longer parameters go in a form
_CHUNK = 4 << 20  # an insert's body is streamed in 4 MiB pieces, never copied whole


@dataclass(frozen=True, slots=True)
class Credentials:
    user: str
    password: str = field(repr=False)


def identifier(name: str) -> str:
    """`name`, if it is a plain lower-case identifier; DDL takes names, which cannot be query parameters."""
    if not _IDENTIFIER.fullmatch(name):
        raise ValueError("a ClickHouse name is 1 to 63 of a-z, 0-9 and _, starting with a letter")
    return name


def _param(value: Value) -> str:
    """A parameter's value in ClickHouse's text format: strings as they are, arrays as `[...]` literals."""
    if value is None:
        return "\\N"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, str):
        return _escaped(value)  # ClickHouse reads a parameter in its escaped text format
    if isinstance(value, UUID | date | int | float):
        return str(value)
    return "[" + ",".join(_array_item(item) for item in value) + "]"


def _escaped(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _array_item(value: Value) -> str:
    if isinstance(value, str | UUID | date):
        quoted = str(value).replace("\\", "\\\\").replace("'", "\\'")
        return f"'{quoted}'"  # one escaped layer: the literal's own
    return _param(value)


class ClickHouse:
    """The client. `query` returns rows; `execute` runs a statement; `insert` sends a body (Parquet, say) to an
    `INSERT … FORMAT …` query. Each takes the credentials of the identity it runs as."""

    def __init__(
        self,
        url: str,
        database: str,
        *,
        timeout_seconds: float = 30.0,
        max_connections: int = 32,
        by_code: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.database = identifier(database)
        self.by_code = by_code  # where new rows of the grid's tables go (HORIZON_SERIES_BY_CODE)
        self._http = httpx.AsyncClient(
            base_url=url,
            timeout=httpx.Timeout(timeout_seconds, connect=5.0),
            limits=httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections),
            transport=transport,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> ClickHouse | None:
        if settings.ch_url is None:
            return None
        return cls(
            settings.ch_url,
            settings.ch_database,
            timeout_seconds=settings.ch_timeout_seconds,
            max_connections=settings.ch_max_connections,
            by_code=settings.series_by_code,
        )

    def target(self, table: str) -> str:
        """The table that new rows of one of the grid's tables go to (02-data-platform §4.3)."""
        return f"{table}_by_code" if self.by_code else table

    async def aclose(self) -> None:
        await self._http.aclose()

    async def query(
        self,
        who: Credentials,
        sql: str,
        params: Mapping[str, Value] | None = None,
        settings: Mapping[str, str | int] | None = None,
        *,
        in_database: bool = True,
    ) -> list[Row]:
        """The rows of a `SELECT` (written without `FORMAT`). `in_database=False` as for `execute`."""
        response = await self._send(
            who, f"{sql}\nFORMAT JSONEachRow", params, settings, body_is_query=True, in_database=in_database
        )
        return [json.loads(line) for line in response.text.split("\n") if line]

    async def parquet(self, who: Credentials, sql: str, params: Mapping[str, Value] | None = None) -> bytes:
        """The rows of a `SELECT` (written without `FORMAT`) as a Parquet file. The server answers when it has all of
        them, so a query that fails half way is an error and not half a file."""
        settings = {"wait_end_of_query": 1}
        response = await self._send(who, f"{sql}\nFORMAT Parquet", params, settings, body_is_query=True)
        return response.content

    async def execute(
        self,
        who: Credentials,
        sql: str,
        params: Mapping[str, Value] | None = None,
        settings: Mapping[str, str | int] | None = None,
        *,
        in_database: bool = True,
        seconds: float | None = None,
    ) -> None:
        """Run a statement. `in_database=False` runs it outside the database, which may not exist yet. `seconds` waits
        that long for the answer, in place of the client's usual timeout."""
        await self._send(who, sql, params, settings, body_is_query=True, in_database=in_database, seconds=seconds)

    async def insert(
        self,
        who: Credentials,
        sql: str,
        body: bytes | memoryview,
        params: Mapping[str, Value] | None = None,
        settings: Mapping[str, str | int] | None = None,
    ) -> None:
        """Send `body` to `sql`, an `INSERT … FORMAT …` query (in the URL, since the body is the data). It may run
        as long as the batch profile allows (`INSERT_TIMEOUT_SECONDS`), not the client's usual timeout."""
        await self._send(who, sql, params, settings, body_is_query=False, body=memoryview(body))

    async def _send(
        self,
        who: Credentials,
        sql: str,
        params: Mapping[str, Value] | None,
        settings: Mapping[str, str | int] | None,
        *,
        body_is_query: bool,
        body: memoryview | None = None,
        in_database: bool = True,
        seconds: float | None = None,
    ) -> httpx.Response:
        query: dict[str, str] = {"database": self.database} if in_database else {}
        query |= {f"param_{name}": _param(value) for name, value in (params or {}).items()}
        query |= {name: str(value) for name, value in (settings or {}).items()}
        content: bytes | AsyncIterator[bytes] | None
        fields: dict[str, tuple[None, bytes]] | None = None
        timeout = None if seconds is None else httpx.Timeout(seconds, connect=5.0)
        if body_is_query and len(urlencode(query)) > _ADDRESS:
            # A form's fields may be 131,072 characters long, each one.
            fields = {"query": (None, sql.encode())}
            for name in [name for name in query if name.startswith("param_")]:
                fields[name] = (None, query.pop(name).encode())
            content = None
        elif body_is_query:
            content = sql.encode()
        else:
            query["query"] = sql
            content = _pieces(body if body is not None else memoryview(b""))
            timeout = httpx.Timeout(INSERT_TIMEOUT_SECONDS, connect=5.0)
        headers = {"X-ClickHouse-User": who.user, "X-ClickHouse-Key": who.password}
        try:
            response = await self._http.post(
                "/",
                params=query,
                content=content,
                files=fields,
                headers=headers,
                timeout=timeout or httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.TransportError as error:  # no answer; never the request, which holds the credentials
            raise ClickHouseError(UNREACHABLE, type(error).__name__) from None
        if response.status_code != 200:
            code = int(response.headers.get("X-ClickHouse-Exception-Code") or 0)
            found = _ERROR_NAME.search(response.text.strip())
            raise ClickHouseError(code, found.group(1) if found else f"HTTP_{response.status_code}")
        return response


async def _pieces(body: memoryview) -> AsyncIterator[bytes]:
    for start in range(0, body.nbytes, _CHUNK):
        yield bytes(body[start : start + _CHUNK])


def check_runtime(settings: Settings, *, needs_projections: bool) -> None:
    """Refuse a runtime's settings that would weaken tenant isolation or publication. Outside the local
    environments: the ClickHouse administrator is never in a runtime (it bypasses every row policy; only the
    migration job and operator jobs hold it), and a runtime that publishes runs (`needs_projections`) needs
    ClickHouse, so that a missing variable never publishes a run without its projections."""
    if settings.is_local:
        return
    if settings.ch_admin_user is not None or settings.ch_admin_password is not None:
        raise SettingsError("the ClickHouse administrator (HORIZON_CH_ADMIN_*) is for jobs, never a runtime")
    if needs_projections and not settings.clickhouse_configured:
        raise SettingsError("runs are published after their projections; set HORIZON_CH_URL and HORIZON_CH_KEY")


@dataclass(frozen=True, slots=True)
class Serving:
    """Reads of the serving store for a tenant, as that tenant's reader (`t_<tenant>`, the `interactive`
    profile): its row policy shows it its own rows only, whatever the query says."""

    clickhouse: ClickHouse
    identities: TenantIdentities

    async def query(self, context: TenantContext, sql: str, params: Mapping[str, Value] | None = None) -> list[Row]:
        return await self.clickhouse.query(await self.identities.reader(context.tenant_id), sql, params)


# ---- tenant identities --------------------------------------------------------------------------------------- #


def reader_name(tenant_id: UUID) -> str:
    return f"t_{tenant_id.hex}"


def batch_name(tenant_id: UUID) -> str:
    return f"t_{tenant_id.hex}_batch"


def retention_name(database: str) -> str:
    return f"{identifier(database)}_retention"


def tenant_users_name(database: str) -> str:
    return f"{identifier(database)}_tenant_users"


class TenantIdentities:
    """The credentials of each tenant's ClickHouse users, derived by the key service and cached in memory."""

    def __init__(self, keys: KeyService, key_ref: str, version: int) -> None:
        self._keys = keys
        self._key_ref = key_ref
        self._version = version
        self._cache: OrderedDict[str, str] = OrderedDict()

    @classmethod
    def from_settings(cls, settings: Settings) -> TenantIdentities | None:
        keys = key_service_from_settings(settings)
        if keys is None or settings.ch_key is None:
            return None
        return cls(keys, settings.ch_key, settings.ch_password_version)

    def previous(self) -> TenantIdentities | None:
        """The identities of the version before this one, which a rotation keeps valid until every runtime has
        the new one; None for the first version."""
        return TenantIdentities(self._keys, self._key_ref, self._version - 1) if self._version > 1 else None

    async def reader(self, tenant_id: UUID) -> Credentials:
        return await self._credentials(reader_name(tenant_id))

    async def batch(self, tenant_id: UUID) -> Credentials:
        return await self._credentials(batch_name(tenant_id))

    async def retention(self, database: str) -> Credentials:
        return await self._credentials(retention_name(database))

    async def tenant_users(self, database: str) -> Credentials:
        """What makes the users of tenants (`create_tenant_users`)."""
        return await self._credentials(tenant_users_name(database))

    async def _credentials(self, user: str) -> Credentials:
        password = self._cache.get(user)
        if password is None:
            message = b"horizon.clickhouse-password\x00" + user.encode() + b"\x00v" + str(self._version).encode()
            mac = await self._keys.sign(self._key_ref, message)
            password = base64.urlsafe_b64encode(mac).rstrip(b"=").decode()
            self._cache[user] = password
            if len(self._cache) > _PASSWORD_CACHE:
                self._cache.popitem(last=False)
        else:
            self._cache.move_to_end(user)
        return Credentials(user, password)


def _accepted(current: Credentials, previous: Credentials | None) -> str:
    """What a user signs in with: its password, and the one before it while a rotation goes on."""
    hashes = [hashlib.sha256(one.password.encode()).hexdigest() for one in (current, previous) if one is not None]
    return ", ".join(f"sha256_hash BY '{digest}'" for digest in hashes)


async def _tenant_users(
    database: str, identities: TenantIdentities, tenant_id: UUID, *, keep_previous: bool = True
) -> list[tuple[str, str, str, str]]:
    """The tenant's two users: the name, what it signs in with, the role and the settings of each."""
    previous = identities.previous() if keep_previous else None
    tenant = str(UUID(str(tenant_id)))  # canonical: nothing but hex digits and dashes
    reader, batch = await identities.reader(tenant_id), await identities.batch(tenant_id)
    older = (await previous.reader(tenant_id), await previous.batch(tenant_id)) if previous else (None, None)
    return [
        (
            identifier(current.user),
            _accepted(current, before),
            identifier(f"{database}_{role}"),
            f"PROFILE '{identifier(f'{database}_{profile}')}', SQL_tenant_id = '{tenant}' CONST",
        )
        for current, before, role, profile in (
            (reader, older[0], "reader", "interactive"),
            (batch, older[1], "batch", "batch"),
        )
    ]


async def create_tenant_users(clickhouse: ClickHouse, identities: TenantIdentities, tenant_id: UUID) -> None:
    """Make a new tenant's two users, as the user that can do only this (`ensure_service_users`). Each is made in one
    statement, so it is whole or not there, and one that exists is left as it is: safe to repeat."""
    maker = await identities.tenant_users(clickhouse.database)
    for name, accepted, role, settings in await _tenant_users(clickhouse.database, identities, tenant_id):
        await clickhouse.execute(
            maker,
            f"CREATE USER IF NOT EXISTS {name} IDENTIFIED WITH {accepted} DEFAULT ROLE {role} SETTINGS {settings}",
        )


async def provision_tenant(
    clickhouse: ClickHouse,
    admin: Credentials,
    identities: TenantIdentities,
    tenant_id: UUID,
    *,
    keep_previous: bool = True,
) -> None:
    """Create the tenant's two users, or bring them to their current passwords, setting, role and profile, as the
    administrator. Safe to repeat: `admin clickhouse-identities` runs it for existing tenants.

    A rotation is two passes. With a new `HORIZON_CH_PASSWORD_VERSION` in the job, the first pass makes each user
    accept the new password and the previous one (`keep_previous`), so runtimes still on the previous version keep
    working while they roll out. Once every runtime has the new version, a pass without `keep_previous` retires the
    previous password."""
    for name, accepted, role, settings in await _tenant_users(
        clickhouse.database, identities, tenant_id, keep_previous=keep_previous
    ):
        await clickhouse.execute(admin, f"CREATE USER IF NOT EXISTS {name} IDENTIFIED WITH {accepted}")
        await clickhouse.execute(admin, f"ALTER USER {name} IDENTIFIED WITH {accepted} SETTINGS {settings}")
        await clickhouse.execute(admin, f"GRANT {role} TO {name}")
        await clickhouse.execute(admin, f"SET DEFAULT ROLE {role} TO {name}")


async def provision_retention(
    clickhouse: ClickHouse, admin: Credentials, identities: TenantIdentities, *, keep_previous: bool = True
) -> None:
    """Create the retention user, or bring it to its current password, role and profile; rotated like the tenants'
    users (`provision_tenant`). Safe to repeat."""
    database = clickhouse.database
    previous = identities.previous() if keep_previous else None
    current, older = await identities.retention(database), await previous.retention(database) if previous else None
    await provision_service(clickhouse, admin, current, older, f"PROFILE '{identifier(current.user)}'")


async def provision_tenant_users_maker(
    clickhouse: ClickHouse, admin: Credentials, identities: TenantIdentities, *, keep_previous: bool = True
) -> None:
    """The same for the user that makes the users of tenants (`create_tenant_users`)."""
    database = clickhouse.database
    previous = identities.previous() if keep_previous else None
    current, older = (
        await identities.tenant_users(database),
        await previous.tenant_users(database) if previous else None,
    )
    await provision_service(clickhouse, admin, current, older, None)


async def provision_service(
    clickhouse: ClickHouse, admin: Credentials, current: Credentials, previous: Credentials | None, settings: str | None
) -> None:
    """A user that is no tenant's, with the role of its own name."""
    name, accepted = identifier(current.user), _accepted(current, previous)
    has = f" SETTINGS {settings}" if settings else ""
    await clickhouse.execute(admin, f"CREATE USER IF NOT EXISTS {name} IDENTIFIED WITH {accepted}")
    await clickhouse.execute(admin, f"ALTER USER {name} IDENTIFIED WITH {accepted}{has}")
    await clickhouse.execute(admin, f"GRANT {name} TO {name}")
    await clickhouse.execute(admin, f"SET DEFAULT ROLE {name} TO {name}")


async def ensure_service_users(clickhouse: ClickHouse, admin: Credentials, identities: TenantIdentities) -> list[str]:
    """Make the retention user and the one that makes the users of tenants, each when there is none; which were made.
    The migration job calls it. It leaves an existing one as it is: a rotation is `admin clickhouse-identities`."""
    made = []
    for name, provision in (
        (retention_name(clickhouse.database), provision_retention),
        (tenant_users_name(clickhouse.database), provision_tenant_users_maker),
    ):  # looked for first: the key service is asked only for one that is missing
        if not await clickhouse.query(
            admin, "SELECT name FROM system.users WHERE name = {name:String}", {"name": name}
        ):
            await provision(clickhouse, admin, identities)
            made.append(name)
    return made


def admin_credentials(settings: Settings) -> Credentials | None:
    """The administrator, for migrations and operator jobs only; no runtime role holds it."""
    if settings.ch_admin_user is None or settings.ch_admin_password is None:
        return None
    return Credentials(settings.ch_admin_user, settings.ch_admin_password.get_secret_value())
