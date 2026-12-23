"""identity: a tenant's API keys (issue #399, ADR-0024).

- `identity.api_keys` holds the SHA-256 of each key's secret, never the key. The API inserts and reads keys, and may
  change one thing: when a key was revoked. A key is never deleted, so the audit log's ids keep their meaning.
  A trigger makes a revocation final, whatever the role.
- `audit.events.actor_type` accepts `api_key`: what a key does is recorded under its id. Code from before
  this revision cannot read such an event, so after the first one a rollback breaks `GET /v1/audit-events` for its
  tenant.

Revision ID: 2d7f4b9c1e60
Revises: 4b8e1d6f2a97
Create Date: 2026-12-23 15:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "2d7f4b9c1e60"
down_revision: str | Sequence[str] | None = "4b8e1d6f2a97"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _actor_types(*types: str, checked: str = "") -> None:
    allowed = ", ".join(f"'{name}'" for name in types)
    op.execute(
        f"""
        ALTER TABLE audit.events
            DROP CONSTRAINT events_actor_type_check,
            ADD CONSTRAINT events_actor_type_check CHECK (actor_type IN ({allowed})){checked}
        """
    )


def upgrade() -> None:
    op.execute("CREATE SCHEMA identity")
    op.execute(
        """
        CREATE TABLE identity.api_keys (
            tenant_id uuid NOT NULL REFERENCES tenancy.tenants (id),
            id uuid NOT NULL,
            name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 128),
            secret_sha256 bytea NOT NULL CHECK (octet_length(secret_sha256) = 32),
            permissions text[] NOT NULL CHECK (
                cardinality(permissions) > 0
                AND permissions <@ ARRAY['data.read', 'data.ingest', 'forecast_runs.start']
            ),
            created_by text NOT NULL CHECK (created_by <> ''),
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            revoked_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            CHECK (expires_at > created_at AND expires_at <= created_at + interval '8784 hours')
        )
        """
    )
    for statement in tenant_isolation_statements("api_keys", schema="identity"):
        op.execute(statement)
    op.execute(
        """
        CREATE FUNCTION identity.keep_revoked() RETURNS trigger LANGUAGE plpgsql SET search_path = '' AS $$
        BEGIN
            RAISE EXCEPTION 'a revoked API key cannot change' USING ERRCODE = 'restrict_violation';
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER keep_revoked BEFORE UPDATE ON identity.api_keys FOR EACH ROW "
        "WHEN (OLD.revoked_at IS NOT NULL) EXECUTE FUNCTION identity.keep_revoked()"
    )
    op.execute("GRANT USAGE ON SCHEMA identity TO api_rt")
    op.execute("GRANT SELECT, INSERT, UPDATE (revoked_at) ON identity.api_keys TO api_rt")
    _actor_types("user", "system", "operator", "agent", "api_key")


def downgrade() -> None:
    # The log is append-only: events of keys stay, and the old check holds for new rows only.
    _actor_types("user", "system", "operator", "agent", checked=" NOT VALID")
    op.execute("DROP TABLE identity.api_keys")
    op.execute("DROP FUNCTION identity.keep_revoked()")
    op.execute("REVOKE USAGE ON SCHEMA identity FROM api_rt")
    op.execute("DROP SCHEMA identity")
