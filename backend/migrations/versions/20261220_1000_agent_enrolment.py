"""Bridge Agent enrolment and certificate rotation (issue #34, ADR-0022).

- `ingestion.agents` gains the `pending` status: an agent a tenant admin created, whose one-time enrolment code
  (its SHA-256, `enrolment_code_sha256`, until `enrolment_expires_at`) has not been used yet. Enrolment makes the
  agent active with its first certificate and clears the code, so a code works once.
- `certificate_expires_at`: when the current certificate ends. `next_certificate_sha256` and its expiry: the
  certificate a rotation signed. The agent's first request with it makes it current, so a rotation whose answer
  was lost leaves the agent working with the old one.
- `api_rt` may insert a pending agent (its key, name, status and code) and nothing else on the table.

Revision ID: e8b3c5d1f720
Revises: 7d2f9a4c6e81
Create Date: 2026-12-20 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e8b3c5d1f720"
down_revision: str | Sequence[str] | None = "7d2f9a4c6e81"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SHA256 = "~ '^[0-9a-f]{64}$'"


def upgrade() -> None:
    op.execute(
        f"""
        ALTER TABLE ingestion.agents
            ALTER COLUMN certificate_sha256 DROP NOT NULL,
            ADD COLUMN certificate_expires_at timestamptz,
            ADD COLUMN next_certificate_sha256 text
                CONSTRAINT agents_next_certificate_sha256_check CHECK (next_certificate_sha256 {SHA256}),
            ADD COLUMN next_certificate_expires_at timestamptz,
            ADD COLUMN enrolment_code_sha256 text
                CONSTRAINT agents_enrolment_code_sha256_check CHECK (enrolment_code_sha256 {SHA256}),
            ADD COLUMN enrolment_expires_at timestamptz,
            DROP CONSTRAINT agents_status_check,
            ADD CONSTRAINT agents_status_check CHECK (status IN ('pending', 'active', 'revoked')),
            ADD CONSTRAINT agents_pending_code CHECK ((status = 'pending') = (enrolment_code_sha256 IS NOT NULL)),
            ADD CONSTRAINT agents_code_expiry CHECK ((enrolment_code_sha256 IS NULL) = (enrolment_expires_at IS NULL)),
            ADD CONSTRAINT agents_active_certificate CHECK (status <> 'active' OR certificate_sha256 IS NOT NULL),
            ADD CONSTRAINT agents_pending_certificate CHECK (status <> 'pending' OR certificate_sha256 IS NULL),
            ADD CONSTRAINT agents_next_expiry
                CHECK ((next_certificate_sha256 IS NULL) = (next_certificate_expires_at IS NULL)),
            ADD CONSTRAINT agents_enrolment_code_key UNIQUE (tenant_id, enrolment_code_sha256),
            ADD CONSTRAINT agents_next_certificate_key UNIQUE (tenant_id, next_certificate_sha256)
        """
    )
    op.execute(
        "GRANT INSERT (tenant_id, id, name, status, enrolment_code_sha256, enrolment_expires_at) "
        "ON ingestion.agents TO api_rt"
    )


def downgrade() -> None:
    op.execute("REVOKE ALL ON ingestion.agents FROM api_rt")
    op.execute("DELETE FROM ingestion.agents WHERE certificate_sha256 IS NULL")
    op.execute(
        """
        ALTER TABLE ingestion.agents
            DROP CONSTRAINT agents_next_certificate_key,
            DROP CONSTRAINT agents_enrolment_code_key,
            DROP CONSTRAINT agents_next_expiry,
            DROP CONSTRAINT agents_pending_certificate,
            DROP CONSTRAINT agents_active_certificate,
            DROP CONSTRAINT agents_code_expiry,
            DROP CONSTRAINT agents_pending_code,
            DROP CONSTRAINT agents_status_check,
            ADD CONSTRAINT agents_status_check CHECK (status IN ('active', 'revoked')),
            DROP COLUMN enrolment_expires_at,
            DROP COLUMN enrolment_code_sha256,
            DROP COLUMN next_certificate_expires_at,
            DROP COLUMN next_certificate_sha256,
            DROP COLUMN certificate_expires_at,
            ALTER COLUMN certificate_sha256 SET NOT NULL
        """
    )
