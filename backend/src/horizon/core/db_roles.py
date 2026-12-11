"""PostgreSQL roles (08-multi-tenancy-and-security §4.3, ADR-0016 §2).

- `horizon_owner`, used by migrations only: owns the schemas and tables and runs DDL; still subject to forced RLS.
- `api_rt` and `worker_rt`, the `api` and `worker` runtimes: connect, plus the DML each migration grants
  (`backend/migrations/privileges.toml`); `NOBYPASSRLS`, owners of nothing, not members of the owner.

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
RUNTIME_ROLES: tuple[str, ...] = (API, WORKER)
ADMIN = "horizon"  # the local stack's superuser (compose POSTGRES_USER): runs the bootstrap, never a runtime
LOCAL_DATABASE_ROLES: frozenset[str] = frozenset({OWNER, *RUNTIME_ROLES, ADMIN})

_OWNER_ATTRIBUTES = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT"
_RUNTIME_ATTRIBUTES = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT"
_ROLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_ROLE_QUOTED = f'"{OWNER}"'  # a constant, plain identifier


# Built from module constants only, never from input.
_TAKE_OVER_PUBLIC_TABLES = f"""DO $$ DECLARE t record; BEGIN
  FOR t IN SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND pg_get_userbyid(c.relowner) <> '{OWNER}'
  LOOP EXECUTE 'ALTER TABLE public.' || quote_ident(t.relname) || ' OWNER TO {_ROLE_QUOTED}'; END LOOP;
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


def bootstrap_statements(database: str, passwords: Mapping[str, str]) -> list[str]:
    """SQL that creates or updates the roles and prepares `database`. Idempotent; run as an administrator."""
    missing = [role for role in (OWNER, *RUNTIME_ROLES) if role not in passwords]
    if missing:
        raise ValueError(f"no password for {', '.join(missing)}")
    db, owner = _identifier(database), _identifier(OWNER)
    statements: list[str] = []
    for role, attributes in ((OWNER, _OWNER_ATTRIBUTES), *((r, _RUNTIME_ATTRIBUTES) for r in RUNTIME_ROLES)):
        assert _ROLE_NAME.fullmatch(role)
        statements.append(
            f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {_literal(role)}) "
            f"THEN CREATE ROLE {_identifier(role)}; END IF; END $$"
        )
        statements.append(f"ALTER ROLE {_identifier(role)} WITH {attributes} PASSWORD {_literal(passwords[role])}")
    for role in RUNTIME_ROLES:
        statements.append(f"REVOKE {owner} FROM {_identifier(role)}")
    statements += [
        f"REVOKE ALL ON DATABASE {db} FROM PUBLIC",
        f"GRANT CONNECT, CREATE, TEMPORARY ON DATABASE {db} TO {owner}",
        *(f"GRANT CONNECT ON DATABASE {db} TO {_identifier(role)}" for role in RUNTIME_ROLES),
        f"ALTER SCHEMA public OWNER TO {owner}",
        "REVOKE ALL ON SCHEMA public FROM PUBLIC",
        *(f"GRANT USAGE ON SCHEMA public TO {_identifier(role)}" for role in RUNTIME_ROLES),
        # Tables made before the roles existed (an older local volume's `alembic_version`) pass to the owner.
        _TAKE_OVER_PUBLIC_TABLES,
    ]
    return statements


async def bootstrap_database(settings: Settings, passwords: Mapping[str, str]) -> None:
    """Run `bootstrap_statements` on the configured database, as the configured (administrator) user, in one
    transaction under an advisory lock, so concurrent runs (parallel test sessions) do not race."""
    from horizon.core.database import database_url  # here: settings imports this module's role names

    engine = create_async_engine(database_url(settings), poolclass=pool.NullPool)
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext('horizon.db_roles'))")
            for statement in bootstrap_statements(settings.pg_database, passwords):
                await connection.exec_driver_sql(statement)
    finally:
        await engine.dispose()
