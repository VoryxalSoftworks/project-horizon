"""tenancy: a tenant's sign-in through its own identity provider (issue #37, ADR-0032).

- `tenancy.sso_domains` has the domains a tenant says are its own, and whether the DNS record that proves it was found.
- `tenancy.sso_connections` has at most one row per tenant: what its admin asked for, and how making it in Keycloak
  ended. `sign_out` stays set until everybody who came through the connection was signed out. A client secret waits
  there, encrypted under the tenant's key, until Keycloak has it: `api_rt` writes it and cannot read it, and the
  identity worker reads it and deletes it.

Both are tenant tables under forced RLS. Who asked for a change is in the audit log only.

Revision ID: 8c4e1a7f3d92
Revises: 6f2b9d4e8a13
Create Date: 2026-12-28 20:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "8c4e1a7f3d92"
down_revision: str | Sequence[str] | None = "6f2b9d4e8a13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ERROR = "text CHECK (error_code ~ '^[a-z][a-z0-9_]{0,63}$')"
SHOWN = (
    "tenant_id, provider, settings, pairs, enabled, secret_ends_on, sign_out, version, status, error_code, changed_at"
)
ASKED = "provider, settings, pairs, enabled, secret_ends_on, secret, secret_key, sign_out, version, status, error_code"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE tenancy.sso_domains (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            name text NOT NULL CHECK (char_length(name) BETWEEN 4 AND 220 AND name = lower(name)),
            token text NOT NULL CHECK (token ~ '^[0-9a-f]{{32}}$'),
            state text NOT NULL CHECK (state IN ('pending', 'checking', 'proven', 'removing')),
            error_code {ERROR},
            changed_at timestamptz NOT NULL DEFAULT now(),
            proven_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, name)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE tenancy.sso_connections (
            tenant_id uuid PRIMARY KEY REFERENCES tenancy.tenants (id),
            provider text NOT NULL CHECK (provider IN ('entra', 'google', 'okta', 'saml')),
            settings jsonb NOT NULL CHECK (jsonb_typeof(settings) = 'object'),
            pairs jsonb NOT NULL CHECK (jsonb_typeof(pairs) = 'array' AND jsonb_array_length(pairs) <= 50),
            enabled boolean NOT NULL,
            secret_ends_on date,
            secret bytea,
            secret_key bytea,
            sign_out boolean NOT NULL DEFAULT false,
            version integer NOT NULL CHECK (version > 0),
            status text NOT NULL CHECK (status IN ('running', 'done', 'failed')),
            error_code {ERROR},
            changed_at timestamptz NOT NULL DEFAULT now(),
            CHECK ((secret IS NULL) = (secret_key IS NULL)),
            CHECK ((status = 'failed') = (error_code IS NOT NULL))
        )
        """
    )
    for table in ("sso_domains", "sso_connections"):
        for statement in tenant_isolation_statements(table, schema="tenancy"):
            op.execute(statement)
    op.execute("GRANT SELECT, INSERT, UPDATE (state, error_code, changed_at) ON tenancy.sso_domains TO api_rt")
    op.execute(f"GRANT SELECT ({SHOWN}) ON tenancy.sso_connections TO api_rt")
    op.execute(f"GRANT INSERT (tenant_id, {ASKED}) ON tenancy.sso_connections TO api_rt")
    op.execute(f"GRANT UPDATE ({ASKED}, changed_at) ON tenancy.sso_connections TO api_rt")
    op.execute("GRANT SELECT, DELETE ON tenancy.sso_domains TO identity_rt")
    op.execute("GRANT UPDATE (state, error_code, changed_at, proven_at) ON tenancy.sso_domains TO identity_rt")
    op.execute("GRANT SELECT ON tenancy.sso_connections TO identity_rt")
    op.execute(
        "GRANT UPDATE (secret, secret_key, sign_out, status, error_code) ON tenancy.sso_connections TO identity_rt"
    )


def downgrade() -> None:
    op.execute("DROP TABLE tenancy.sso_connections")
    op.execute("DROP TABLE tenancy.sso_domains")
