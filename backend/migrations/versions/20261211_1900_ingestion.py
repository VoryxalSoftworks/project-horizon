"""ingestion: file uploads, saved column mappings and batches (02-data-platform §2; issue #16).

Every table is a tenant table: forced RLS, a key led by `tenant_id`, and foreign keys that include
`tenant_id`, so no row can point at another tenant's row (foreign key checks bypass RLS).

- `uploads`: one row per file a tenant sends to the lake with a pre-signed URL. The API records it; the
  worker records what inspection found (checksum, header) or why it rejected the file.
- `column_mappings`: one per tenant, dataset and header signature, so a file with the same columns reuses
  it. Saving it again bumps `version`.
- `batches`: at most one per upload (`UNIQUE (tenant_id, upload_id)`): ingestion is idempotent per upload.
  The batch keeps the mapping it used, as it was, so a later edit of the mapping does not change its meaning.

Revision ID: 5d7e9a1c3b20
Revises: 5d2f8a91c3e4
Create Date: 2026-12-11 19:00:00
"""

from collections.abc import Sequence

from alembic import op

from horizon.core.tenant_tables import tenant_isolation_statements

revision: str = "5d7e9a1c3b20"
down_revision: str | Sequence[str] | None = "5d2f8a91c3e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("uploads", "column_mappings", "batches")
SHA256 = "text CHECK ({0} ~ '^[0-9a-f]{{64}}$')"
GRANTS = {
    "api_rt": {
        "uploads": "SELECT, INSERT",
        "column_mappings": "SELECT, INSERT, UPDATE",
        "batches": "SELECT, INSERT",
    },
    "worker_rt": {
        "uploads": "SELECT, UPDATE",
        "column_mappings": "SELECT",
        "batches": "SELECT, UPDATE",
    },
}


def upgrade() -> None:
    op.execute("CREATE SCHEMA ingestion")
    op.execute("GRANT USAGE ON SCHEMA ingestion TO api_rt, worker_rt")
    op.execute(
        f"""
        CREATE TABLE ingestion.uploads (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            filename text NOT NULL CHECK (char_length(filename) BETWEEN 1 AND 255),
            file_format text NOT NULL CHECK (file_format IN ('csv', 'xlsx')),
            size bigint NOT NULL CHECK (size > 0),
            object_key text NOT NULL,
            status text NOT NULL DEFAULT 'awaiting_file'
                CHECK (status IN ('awaiting_file', 'inspected', 'rejected')),
            sha256 {SHA256.format("sha256")},
            header jsonb CHECK (jsonb_typeof(header) = 'array'),
            header_signature {SHA256.format("header_signature")},
            rejection text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, object_key),
            CHECK (
                (status = 'inspected') = (sha256 IS NOT NULL AND header IS NOT NULL AND header_signature IS NOT NULL)
            ),
            CHECK ((status = 'rejected') = (rejection IS NOT NULL))
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE ingestion.column_mappings (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            dataset text NOT NULL,
            header_signature {SHA256.format("header_signature")} NOT NULL,
            mapping jsonb NOT NULL CHECK (jsonb_typeof(mapping) = 'object'),
            version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, dataset, header_signature)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ingestion.batches (
            tenant_id uuid NOT NULL,
            id uuid NOT NULL,
            upload_id uuid NOT NULL,
            dataset text NOT NULL,
            contract_version integer NOT NULL,
            mapping_id uuid NOT NULL,
            mapping_version integer NOT NULL,
            mapping jsonb NOT NULL CHECK (jsonb_typeof(mapping) = 'object'),
            status text NOT NULL DEFAULT 'staging' CHECK (status IN ('staging', 'staged', 'failed')),
            ingest_date date NOT NULL,
            raw_prefix text,
            rows bigint CHECK (rows >= 0),
            problems jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(problems) = 'array'),
            created_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, upload_id),
            FOREIGN KEY (tenant_id, upload_id) REFERENCES ingestion.uploads (tenant_id, id),
            FOREIGN KEY (tenant_id, mapping_id) REFERENCES ingestion.column_mappings (tenant_id, id),
            CHECK ((status = 'staged') = (raw_prefix IS NOT NULL AND rows IS NOT NULL)),
            CHECK ((status = 'staging') = (finished_at IS NULL))
        )
        """
    )
    op.execute("CREATE INDEX ix_batches_mapping ON ingestion.batches (tenant_id, mapping_id)")

    for table in TABLES:
        for statement in tenant_isolation_statements(table, schema="ingestion"):
            op.execute(statement)
    for role, tables in GRANTS.items():
        for table, privileges in tables.items():
            op.execute(f"GRANT {privileges} ON ingestion.{table} TO {role}")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE ingestion.{table}")
    op.execute("DROP SCHEMA ingestion")  # fails, rather than drop it too, if anything else is in the schema
