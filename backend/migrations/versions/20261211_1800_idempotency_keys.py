"""platform: idempotency keys of the API (09-api-design §3.4, horizon.core.http.idempotency).

A tenant table: forced RLS and a key led by `tenant_id`. A key is written in the same transaction as what its
request creates; the API inserts it, stores the response and takes over an expired key, so it needs INSERT,
SELECT and UPDATE. Removing expired keys is a scheduled job's work: it runs per tenant (forced RLS), which the
index on `(tenant_id, created_at)` serves.

Revision ID: 5d2f8a91c3e4
Revises: 8c4e1a7d2b90
Create Date: 2026-12-11 18:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5d2f8a91c3e4"
down_revision: str | Sequence[str] | None = "8c4e1a7d2b90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA platform")
    op.execute("GRANT USAGE ON SCHEMA platform TO api_rt")
    op.execute(
        """
        CREATE TABLE platform.idempotency_keys (
            tenant_id uuid NOT NULL,
            key text NOT NULL CHECK (char_length(key) BETWEEN 1 AND 255),
            request_hash bytea NOT NULL CHECK (length(request_hash) = 32),
            response_status smallint CHECK (response_status BETWEEN 100 AND 599),
            response_headers jsonb CHECK (jsonb_typeof(response_headers) = 'object'),
            response_body bytea CHECK (length(response_body) <= 65536),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, key)
        )
        """
    )
    op.execute("CREATE INDEX ix_idempotency_keys_tenant_created ON platform.idempotency_keys (tenant_id, created_at)")
    for statement in tenant_isolation_statements("idempotency_keys", schema="platform"):
        op.execute(statement)
    op.execute("GRANT INSERT, SELECT, UPDATE ON platform.idempotency_keys TO api_rt")


def downgrade() -> None:
    op.execute("DROP TABLE platform.idempotency_keys")
    op.execute("DROP SCHEMA platform")  # fails, rather than drop it too, if anything else is in the schema
