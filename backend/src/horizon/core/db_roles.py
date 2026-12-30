"""PostgreSQL roles (08-multi-tenancy-and-security §4.3, ADR-0016 §2).

- `horizon_owner`, used by migrations only: owns the schemas and tables and runs DDL; still subject to forced RLS.
- `api_rt`, `worker_rt` and `ingest_rt`, the `api`, `worker` and ingestion gateway runtimes: connect, plus the
  DML each migration grants (`backend/migrations/privileges.toml`); `NOBYPASSRLS`, owners of nothing, not members
  of the owner.
- `audit_rt`, the audit worker that seals and checks the audit log's days (08 §10): reads the log, one tenant
  at a time, and nothing else. A runtime of its own, so the worker keeps inserting events without reading them.
- `identity_rt`, the identity worker and the operator's member commands (ADR-0023): writes a tenant's members, whose
  e-mails no other runtime but the API reads, and records what it changed.
- `offboard_rt`, the operator commands that close and reopen a tenant (ADR-0026). No running process holds it.
- `subject_rt`, the operator commands that export, correct and delete a user's personal data (ADR-0027). No running
  process holds it.
- `console_rt`, the internal admin console (ADR-0031): the one role that lists tenants; it reads their plans, usage and
  feature flags, and changes plans and the platform's decisions on flags, one tenant at a time. It has no grant on a
  table with business data, only on the views of support access (ADR-0034), which are empty unless a tenant admin
  allows it.
- `provision_rt`, the provisioner (ADR-0031): creates the tenants that the console asked for. It reads the requests, one
  tenant's row at a time and the ids in `core.due_work`, where it adds rows and changes none. It has no grant on
  business data.
- `supplier_rt`, the supplier portal (ADR-0036): people from outside a tenant. It has no grant on a table or a
  view, only on the functions of the schema `supplier_portal`, which answer to a person whom the tenant let in.

Roles belong to the cluster, not to the schema, so migrations never create them (that would put passwords in the
history). `bootstrap_statements` creates or updates them and prepares one database: locally and in CI through
`python -m horizon.entrypoints.db_roles` (run by `make up`); deployed, CloudNativePG declares the same roles on
sandbox (#91) and Aurora gets them in #94, with passwords from External Secrets.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

if TYPE_CHECKING:
    from horizon.core.settings import Settings

OWNER = "horizon_owner"
API = "api_rt"
WORKER = "worker_rt"
INGEST = "ingest_rt"  # the ingestion gateway (ADR-0014): agents, uploads and batches, nothing else
AUDITOR = "audit_rt"  # the audit worker: reads the audit log, nothing else
IDENTITY = "identity_rt"  # the identity worker (ADR-0023): the tenants' members, nothing else
OFFBOARD = "offboard_rt"  # operator commands that close a tenant (ADR-0026): held by no running process
SUBJECT = "subject_rt"  # operator commands for data subject requests (ADR-0027): held by no running process
CONSOLE = "console_rt"  # the internal admin console (ADR-0031): the directory of tenants, their plans, usage and flags
PROVISIONER = "provision_rt"  # the provisioner (ADR-0031): requests for tenants, and the tenant it is creating
SUPPLIER = "supplier_rt"  # the supplier portal (ADR-0036): what was sent to the supplier of the person who asks
RUNTIME_ROLES: tuple[str, ...] = (
    *(API, WORKER, INGEST, AUDITOR, IDENTITY),
    *(OFFBOARD, SUBJECT, CONSOLE, PROVISIONER, SUPPLIER),
)
ADMIN = "horizon"  # the local stack's superuser (compose POSTGRES_USER): runs the bootstrap, never a runtime
LOCAL_DATABASE_ROLES: frozenset[str] = frozenset({OWNER, *RUNTIME_ROLES, ADMIN})

_OWNER_ATTRIBUTES = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT"
_RUNTIME_ATTRIBUTES = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT"
_ROLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_ROLE_QUOTED = f'"{OWNER}"'  # a constant, plain identifier
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


# Built from module constants only, never from input. Only `public` existed before the roles.
_TAKE_OVER_PUBLIC_OBJECTS = f"""DO $$ DECLARE t record; BEGIN
  FOR t IN SELECT c.relname, CASE c.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW'
                                            WHEN 'm' THEN 'MATERIALIZED VIEW' ELSE 'TABLE' END AS kind
           FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'S', 'v', 'm')
             AND pg_get_userbyid(c.relowner) <> '{OWNER}'
             -- a sequence owned by a column follows its table
             AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = c.oid AND d.deptype IN ('a', 'i'))
  LOOP EXECUTE 'ALTER ' || t.kind || ' public.' || quote_ident(t.relname) || ' OWNER TO {_ROLE_QUOTED}'; END LOOP;
END $$"""  # noqa: S608 - module constants only


def local_password(role: str) -> str:
    """The synthetic password of a role on the local stack; never used outside the local environments."""
    return "horizon" if role == ADMIN else f"{role}-local"


def local_passwords() -> dict[str, str]:
    return {role: local_password(role) for role in (OWNER, *RUNTIME_ROLES)}


def _identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def role_statements(passwords: Mapping[str, str]) -> list[str]:
    """SQL that creates or updates the cluster-wide roles. Idempotent; run as an administrator."""
    missing = [role for role in (OWNER, *RUNTIME_ROLES) if role not in passwords]
    if missing:
        raise ValueError(f"no password for {', '.join(missing)}")
    statements: list[str] = []
    for role, attributes in ((OWNER, _OWNER_ATTRIBUTES), *((r, _RUNTIME_ATTRIBUTES) for r in RUNTIME_ROLES)):
        assert _ROLE_NAME.fullmatch(role)
        statements.append(
            f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {_literal(role)}) "
            f"THEN CREATE ROLE {_identifier(role)}; END IF; END $$"
        )
        statements.append(f"ALTER ROLE {_identifier(role)} WITH {attributes} PASSWORD {_literal(passwords[role])}")
    statements += [f"REVOKE {_identifier(OWNER)} FROM {_identifier(role)}" for role in RUNTIME_ROLES]
    return statements


def database_statements(database: str) -> list[str]:
    """SQL that prepares one database for the roles; run connected to it, as an administrator."""
    db, owner = _identifier(database), _identifier(OWNER)
    return [
        f"REVOKE ALL ON DATABASE {db} FROM PUBLIC",
        f"GRANT CONNECT, CREATE, TEMPORARY ON DATABASE {db} TO {owner}",
        *(f"GRANT CONNECT ON DATABASE {db} TO {_identifier(role)}" for role in RUNTIME_ROLES),
        f"ALTER SCHEMA public OWNER TO {owner}",
        "REVOKE ALL ON SCHEMA public FROM PUBLIC",
        *(f"GRANT USAGE ON SCHEMA public TO {_identifier(role)}" for role in RUNTIME_ROLES),
        # Objects made before the roles existed (an older local volume's `alembic_version`) pass to the owner.
        _TAKE_OVER_PUBLIC_OBJECTS,
    ]


def bootstrap_statements(database: str, passwords: Mapping[str, str]) -> list[str]:
    return role_statements(passwords) + database_statements(database)


def ensure_local(settings: Settings) -> None:
    """Refuse anything but a local environment on this machine: the bootstrap sets the public local passwords."""
    from horizon.core.settings import LOCAL_ENVIRONMENTS

    if settings.environment not in LOCAL_ENVIRONMENTS:
        local = ", ".join(sorted(LOCAL_ENVIRONMENTS))
        raise ValueError(
            f"the database roles are bootstrapped only in the local environments ({local}); "
            f"{settings.environment!r} declares them in its infrastructure"
        )
    if settings.pg_host not in _LOOPBACK:
        raise ValueError(
            f"the database roles are bootstrapped only on this machine ({', '.join(sorted(_LOOPBACK))}); "
            "HORIZON_PG_HOST names another server"
        )


async def bootstrap_database(settings: Settings, passwords: Mapping[str, str]) -> None:
    """Create or update the roles, then prepare the configured database, as the configured (administrator) user.

    Roles are cluster-wide, so their statements run in the `postgres` database under an advisory lock that every
    bootstrap shares (advisory locks are per database): bootstraps of different databases at once serialize.
    """
    from horizon.core.database import database_url  # here: settings imports this module's role names

    ensure_local(settings)
    url = database_url(settings)
    for target, statements in (
        (url.set(database="postgres"), role_statements(passwords)),
        (url, database_statements(settings.pg_database)),
    ):
        engine = create_async_engine(target, poolclass=pool.NullPool)
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext('horizon.db_roles'))")
                for statement in statements:
                    await connection.exec_driver_sql(statement)
        finally:
            await engine.dispose()


# Every privilege a runtime role holds on a relation (table, view, sequence...) or a column, with grants to
# PUBLIC counted for every role: `information_schema.role_table_grants` hides those, column and sequence grants.
# Parameter $1: the role names. The migration tests compare it with `backend/migrations/privileges.toml`, and
# staging checks it nightly (08-multi-tenancy-and-security §4.4).
RUNTIME_GRANTS = """
WITH runtime AS (SELECT oid, rolname FROM pg_roles WHERE rolname = ANY($1::text[])),
acl AS (
  SELECT n.nspname || '.' || c.relname AS object, a.grantee, a.privilege_type
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN LATERAL aclexplode(c.relacl) a
  WHERE n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
  UNION ALL
  SELECT n.nspname || '.' || c.relname || '(' || att.attname || ')', a.grantee, a.privilege_type
  FROM pg_attribute att JOIN pg_class c ON c.oid = att.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL aclexplode(att.attacl) a
  WHERE NOT att.attisdropped AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
)
SELECT DISTINCT r.rolname AS role, acl.object, acl.privilege_type AS privilege
FROM acl JOIN runtime r ON acl.grantee IN (r.oid, 0)
ORDER BY 1, 2, 3
"""
