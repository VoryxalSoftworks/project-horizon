"""tenancy: the people that a tenant's directory provisions over SCIM (issue #134, ADR-0033).

- `tenancy.scim_users` has who the directory says may come in, never an account: that is made at the first sign-in. The
  API writes what the directory sends and marks the row `due`; the identity worker makes it in Keycloak.
  `account_id` and `shut_out` are the worker's alone. `shut_out` says that SCIM disabled the account, so only then may
  SCIM enable it again. A person who was deleted keeps no name, and no address once the worker is done; the digest of
  the directory's id for them tells the same person from a new one who gets their address.
- `identity.api_keys` accepts a key that holds `scim.provision` and nothing else. Code from before this revision cannot
  read such a key: after the first one, a rollback breaks `GET /v1/api-keys` for its tenant.

A tenant table under forced RLS. It depends on nothing that another open branch adds.

Revision ID: 5b8d1f6a3c97
Revises: 5c1d8f3a9e60
Create Date: 2026-12-29 15:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5b8d1f6a3c97"
down_revision: str | Sequence[str] | None = "5c1d8f3a9e60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEYS = "permissions <@ ARRAY['data.read', 'data.ingest', 'forecast_runs.start']"
SENT = "user_name, address, email, external_id, given_name, family_name, display_name, active, due, changed_at"
CHANGED = f"{SENT}, former_address, former_since, external_digest, refused, updated_at, deleted_at"


def _keys(allowed: str, checked: str = "") -> None:
    op.execute(
        f"""
        ALTER TABLE identity.api_keys
            DROP CONSTRAINT api_keys_permissions_check,
            ADD CONSTRAINT api_keys_permissions_check
                CHECK (cardinality(permissions) > 0 AND ({allowed})){checked}
        """
    )


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE tenancy.scim_users (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            user_name text CHECK (char_length(user_name) BETWEEN 1 AND 256),
            address text CHECK (char_length(address) <= 254 AND address = lower(address)),
            former_address text CHECK (char_length(former_address) <= 254),
            former_since timestamptz,
            email text CHECK (char_length(email) <= 254),
            external_id text CHECK (char_length(external_id) BETWEEN 1 AND 256),
            external_digest text CHECK (external_digest ~ '^[0-9a-f]{64}$'),
            given_name text CHECK (char_length(given_name) <= 256),
            family_name text CHECK (char_length(family_name) <= 256),
            display_name text CHECK (char_length(display_name) <= 256),
            active boolean NOT NULL,
            account_id text CHECK (account_id <> ''),
            shut_out boolean NOT NULL DEFAULT false,
            refused text CHECK (refused ~ '^[a-z][a-z0-9_]{0,63}$'),
            due boolean NOT NULL DEFAULT false,
            changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            deleted_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, account_id),
            CHECK (deleted_at IS NOT NULL OR (user_name IS NOT NULL AND address IS NOT NULL)),
            CHECK (deleted_at IS NULL OR (NOT active AND user_name IS NULL AND email IS NULL AND external_id IS NULL
                AND given_name IS NULL AND family_name IS NULL AND display_name IS NULL)),
            CHECK (account_id IS NOT NULL OR NOT shut_out),
            CHECK ((former_address IS NULL) = (former_since IS NULL))
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX scim_users_user_name ON tenancy.scim_users (tenant_id, lower(user_name)) "
        "WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX scim_users_address ON tenancy.scim_users (tenant_id, address) WHERE deleted_at IS NULL"
    )
    op.execute("CREATE INDEX scim_users_external_id ON tenancy.scim_users (tenant_id, external_id)")
    op.execute("CREATE INDEX scim_users_due ON tenancy.scim_users (tenant_id, changed_at) WHERE due")
    for statement in tenant_isolation_statements("scim_users", schema="tenancy"):
        op.execute(statement)
    op.execute(f"GRANT SELECT, INSERT (tenant_id, id, {SENT}) ON tenancy.scim_users TO api_rt")
    op.execute(f"GRANT UPDATE ({CHANGED}) ON tenancy.scim_users TO api_rt")
    op.execute("GRANT SELECT, DELETE ON tenancy.scim_users TO identity_rt")
    op.execute(
        "GRANT UPDATE (address, former_address, former_since, account_id, shut_out, refused, due) "
        "ON tenancy.scim_users TO identity_rt"
    )
    op.execute("GRANT SELECT, DELETE, UPDATE (account_id) ON tenancy.scim_users TO subject_rt")
    _keys(f"{KEYS} OR permissions = ARRAY['scim.provision']")


def downgrade() -> None:
    # Keys are never deleted, so the old check holds for new rows only.
    _keys(KEYS, checked=" NOT VALID")
    op.execute("DROP TABLE tenancy.scim_users")
