"""PostgreSQL roles (08-multi-tenancy-and-security §4.3): one owner for migrations, one non-owner role per runtime."""

from __future__ import annotations

import pytest

from horizon.core.db_roles import (
    ADMIN,
    API,
    OWNER,
    RUNTIME_ROLES,
    WORKER,
    bootstrap_statements,
    local_password,
)
from horizon.core.settings import load_settings
from horizon.entrypoints.db_roles import main


def _role_statement(statements: list[str], role: str) -> str:
    (statement,) = [s for s in statements if s.startswith(f'ALTER ROLE "{role}" WITH')]
    return statement


def test_runtime_roles_cannot_bypass_rls_or_own_anything() -> None:
    statements = bootstrap_statements("horizon", {role: local_password(role) for role in (OWNER, *RUNTIME_ROLES)})

    for role in RUNTIME_ROLES:
        attributes = _role_statement(statements, role).split(" PASSWORD ")[0]
        for attribute in ("LOGIN", "NOSUPERUSER", "NOBYPASSRLS", "NOCREATEROLE", "NOCREATEDB", "NOINHERIT"):
            assert f" {attribute}" in attributes, (role, attribute)
        assert f'REVOKE "{OWNER}" FROM "{role}"' in statements  # never a member of the owner
    owner = _role_statement(statements, OWNER).split(" PASSWORD ")[0]
    assert " NOSUPERUSER" in owner and " NOBYPASSRLS" in owner and " NOCREATEROLE" in owner


def test_the_owner_owns_the_schema_and_runtimes_only_connect() -> None:
    statements = bootstrap_statements("horizon", {role: local_password(role) for role in (OWNER, *RUNTIME_ROLES)})

    assert f'ALTER SCHEMA public OWNER TO "{OWNER}"' in statements
    assert "REVOKE ALL ON SCHEMA public FROM PUBLIC" in statements
    assert 'REVOKE ALL ON DATABASE "horizon" FROM PUBLIC' in statements
    for role in RUNTIME_ROLES:
        assert f'GRANT CONNECT ON DATABASE "horizon" TO "{role}"' in statements
        assert f'GRANT USAGE ON SCHEMA public TO "{role}"' in statements
    assert not any("CREATE ON SCHEMA" in s and "_rt" in s for s in statements)


def test_passwords_and_names_are_quoted() -> None:
    passwords = {role: local_password(role) for role in (OWNER, *RUNTIME_ROLES)}
    passwords[API] = "it's"

    statements = bootstrap_statements('odd"name', passwords)

    assert "PASSWORD 'it''s'" in _role_statement(statements, API)
    assert 'REVOKE ALL ON DATABASE "odd""name" FROM PUBLIC' in statements


def test_every_role_needs_a_password() -> None:
    with pytest.raises(ValueError, match=WORKER):
        bootstrap_statements("horizon", {OWNER: "x", API: "y"})


@pytest.mark.parametrize(
    ("role", "user"), [(None, API), (API, API), (WORKER, WORKER), (OWNER, OWNER), (ADMIN, "horizon")]
)
def test_each_local_process_defaults_to_its_own_role(role: str | None, user: str) -> None:
    settings = load_settings() if role is None else load_settings(local_database_role=role)

    assert settings.pg_user == user
    assert settings.pg_password is not None
    assert settings.pg_password.get_secret_value() == local_password(user)


def test_an_explicit_user_wins_over_the_local_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_PG_USER", "someone")
    monkeypatch.setenv("HORIZON_PG_PASSWORD", "their-password")

    settings = load_settings(local_database_role=OWNER)

    assert settings.pg_user == "someone"


def test_deployed_processes_get_no_local_credentials(deployed: None) -> None:
    assert load_settings(local_database_role=OWNER).pg_user is None


def test_an_unknown_role_is_refused() -> None:
    with pytest.raises(ValueError, match="nobody"):
        load_settings(local_database_role="nobody")


def test_the_bootstrap_refuses_deployed_environments(deployed: None, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "local" in capsys.readouterr().err


@pytest.mark.parametrize("host", ["10.0.0.5", "db.internal.example", "horizon-pg.sandbox.svc"])
def test_the_bootstrap_refuses_a_database_off_this_machine(
    host: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    from horizon.core.db_roles import bootstrap_database, local_passwords

    monkeypatch.setenv("HORIZON_PG_HOST", host)  # local environment, but a remote server: never reset its roles

    assert main([]) == 2
    assert "127.0.0.1" in capsys.readouterr().err
    with pytest.raises(ValueError, match="127.0.0.1"):
        asyncio.run(bootstrap_database(load_settings(local_database_role=ADMIN), local_passwords()))
