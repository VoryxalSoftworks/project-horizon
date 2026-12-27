"""ingestion: an agent's upload in parts, which it can go on with after a broken link (issue #328).

`part_size` says that the file arrives in parts, `multipart_id` is the store's id of the unfinished upload, and
`url_expires_at` is when the URL of the last part ends: until then the upload counts against the tenant's open uploads.
All are null for a file that is sent whole. The gateway's role may change the last two and nothing else.

Revision ID: 3d8b1f6c9a47
Revises: 6b9e2d4f7a18
Create Date: 2026-12-28 14:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "3d8b1f6c9a47"
down_revision: str | Sequence[str] | None = "6b9e2d4f7a18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE ingestion.uploads"
        " ADD COLUMN part_size integer CHECK (part_size > 0),"
        " ADD COLUMN multipart_id text,"
        " ADD COLUMN url_expires_at timestamptz,"
        " ADD CONSTRAINT uploads_parts_check"
        " CHECK (part_size IS NOT NULL OR (multipart_id IS NULL AND url_expires_at IS NULL))"
    )
    op.execute("GRANT UPDATE (multipart_id, url_expires_at) ON ingestion.uploads TO ingest_rt")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("REVOKE UPDATE (multipart_id, url_expires_at) ON ingestion.uploads FROM ingest_rt")
    op.execute(
        "ALTER TABLE ingestion.uploads DROP CONSTRAINT uploads_parts_check,"
        " DROP COLUMN part_size, DROP COLUMN multipart_id, DROP COLUMN url_expires_at"
    )
